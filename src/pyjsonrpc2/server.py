"""Server-side implementation of the JSON-RPC 2.0 protocol.

This module is transport-agnostic: it does no I/O. `JsonRpcServer.call()` takes a raw
request and returns the raw bytes of the response.
"""

from __future__ import annotations

__all__ = ["JsonRpcError", "JsonRpcServer", "rpc_method"]

import contextlib
import inspect
import logging
from enum import Enum
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar, overload
from weakref import WeakKeyDictionary

from meteorjson import Fragment, loads

from ._common import _ID_TYPES, _SENTINEL, JsonRpcError, _bind_dumps

_LOGGER = logging.getLogger(__name__)
_NO_KWARGS: dict[str, Any] = {}

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Callable, Mapping, Sequence
    from inspect import Signature

    from ._common import _Id, _Sentinel

    F = TypeVar("F", bound=Callable[..., Any])


class _Error(Enum):
    PARSE_ERROR = {"code": -32700, "message": "Parse error"}  # noqa: RUF012
    INVALID_REQUEST = {"code": -32600, "message": "Invalid Request"}  # noqa: RUF012
    METHOD_NOT_FOUND = {"code": -32601, "message": "Method not found"}  # noqa: RUF012
    INVALID_PARAMS = {"code": -32602, "message": "Invalid params"}  # noqa: RUF012
    INTERNAL_ERROR = {"code": -32603, "message": "Internal error"}  # noqa: RUF012

    def __init__(self, body: dict[str, Any]) -> None:
        # A read of `.value` uses a `DynamicClassAttribute` descriptor every time
        self.body = body

    def with_data(self, data: Any) -> dict[str, Any]:
        return dict(self.body, data=data)


@overload
def rpc_method(_func: F) -> F: ...  # pragma: no cover


@overload
def rpc_method(*, name: str | None = None) -> Callable[[F], F]: ...  # pragma: no cover


def rpc_method(
    _func: F | None = None, *, name: str | None = None
) -> Callable[[F], F] | F:
    """Mark a method for registration on a `JsonRpcServer`, under a name of your choice.

    Use it bare (`@rpc_method`) or with arguments (`@rpc_method(name="cube")`). A
    `JsonRpcServer` subclass registers its own marked methods when you create an
    instance of it. `JsonRpcServer.add_object()` registers the marked methods of any
    other object. The `name` argument replaces the name of the function at registration.
    `JsonRpcServer.add_method()` reads that name too. You must give a marked plain
    function to that method yourself.

    Args:
        _func: The function to mark. Python supplies it when you use the decorator bare.
        name: The name that clients use to call the method. Defaults to the name of the
            function itself.

    Returns:
        The same function, with the marker attribute added.

    Raises:
        AttributeError: If the decorator cannot set the marker attribute on the object.

    Example:
        >>> class MathServer(JsonRpcServer):
        ...     @rpc_method
        ...     def square(self, x):
        ...         return x**2
        ...
        ...     @rpc_method(name="cube")
        ...     def calculate_cube(self, x):
        ...         return x**3
    """

    def decorator(f: F, /) -> F:
        try:
            f.__rpc__ = name  # ty: ignore[missing-attribute]
        except AttributeError as e:
            msg = "Could not set the __rpc__ magic attribute"
            raise AttributeError(msg) from e
        return f

    return decorator if _func is None else decorator(_func)


_UNUSABLE: tuple[tuple[str, Callable[[Any], bool]], ...] = (
    ("objects that are not callable", lambda obj: not callable(obj)),
    ("coroutine functions", inspect.iscoroutinefunction),
    ("async generator functions", inspect.isasyncgenfunction),
    ("generator functions", inspect.isgeneratorfunction),
)


def _reject_unusable(methods: Mapping[str, Callable[..., Any]]) -> None:
    """Refuse every name that holds a callable the server cannot use.

    The other kinds of callables would fail to be encoded and sent an internal error. An object that is not
    callable gives -32602 Invalid params instead, which blames the parameters of the
    request.

    Two kinds still pass this check:
     - An instance whose `__call__` is a coroutine function.
     - A callable that returns an object the encoder refuses (handled in `_encode`).

    Args:
        methods: The names and callables to check.

    Raises:
        ValueError: If one or more of the values is a kind that the server cannot use.
    """
    for label, is_unusable in _UNUSABLE:
        found = sorted(name for name, method in methods.items() if is_unusable(method))
        if found:
            names = ", ".join(map(repr, found))
            msg = f"Cannot register {label}: {names}"
            raise ValueError(msg)


class JsonRpcServer:
    """A JSON-RPC 2.0 server that dispatches requests to the methods registered on it.

    The server does no I/O of its own. Give a raw request to `call()`, then send the
    bytes that it returns to the transport of your choice.

    You can register methods in four ways:

    - Give a mapping of names to callables to the constructor.
    - Decorate the methods of a subclass of this class with `rpc_method`.
    - Call `add_method()` to register a single callable.
    - Call `add_object()` to register every `rpc_method` decorated method of an object.

    Read the `methods` property to see the registry. Call `remove_method()` to take one
    name out of it again. Every registration path refuses a callable that the server
    cannot use. See `add_method()` for the kinds that it refuses.

    Example:
        >>> class MathServer(JsonRpcServer):
        ...     @rpc_method
        ...     def square(self, x):
        ...         return x**2
        >>> server = MathServer()
        >>> request = '{"jsonrpc": "2.0", "method": "square", "params": [4], "id": 1}'
        >>> server.call(request)
        b'{"jsonrpc":"2.0","id":1,"result":16}'
    """

    def __init__(
        self,
        methods: Mapping[str, Callable[..., Any]] | None = None,
        *,
        dumps_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Create a server and register its own `rpc_method`-marked methods.

        Args:
            methods: Mapping of RPC method names to the callables to register.
                This path does not read the name set by `rpc_method` on the callables.
            dumps_kwargs: Extra keyword arguments for `meteorjson.dumps()`, such as
                `{"option": meteorjson.OPT_INDENT_2}`.

        Raises:
            ValueError: If `methods` holds a callable that the server cannot use
                (objects that are not callable, coroutines, async generators,
                generators), or if a marked method of this instance is one.
        """
        self._methods: dict[str, Callable[..., Any]] = (
            {} if methods is None else dict(methods)
        )
        _reject_unusable(self._methods)
        self._dumps = _bind_dumps(dumps_kwargs)
        # Weak keys, so that an entry cannot outlive the callable
        self._signatures: WeakKeyDictionary[Callable[..., Any], Signature] = (
            WeakKeyDictionary()
        )
        self._lock = Lock()
        self.add_object(self)

    @property
    def methods(self) -> Mapping[str, Callable[..., Any]]:
        """A read-only view of the registry, from RPC method name to callable.

        The view holds the registry as it was at the moment of the read, and a
        later write does not change it. Read the property again to see the new state.
        """
        # `_methods` is copy-on-write, so the underlying dict is never mutated.
        return MappingProxyType(self._methods)

    def add_object(self, obj: object, *, prefix: str = "") -> None:
        """Register every `rpc_method`-marked method of an object.

        This method is thread safe.

        Args:
            obj: The object to scan for rpc marked routines. Everything else is ignored.
            prefix: Text to put before every name from this object. Use it to keep two
                objects that have the same method names separate.

        Raises:
            ValueError: If two marked methods resolve to the same name, if the server
                cannot use one or more of the methods (objects that are not callable,
                coroutines, async generators, generators), or if one or more of the new
                names are already registered.
        """
        new: dict[str, Callable[..., Any]] = {}
        duplicate: set[str] = set()
        for name, method in inspect.getmembers(obj, inspect.isroutine):
            if hasattr(method, "__rpc__"):
                key = prefix + (method.__rpc__ or name)
                if key in new:
                    duplicate.add(key)
                new[key] = method
        if duplicate:
            names = ", ".join(map(repr, sorted(duplicate)))
            msg = f"Duplicate method names: {names}"
            raise ValueError(msg)
        _reject_unusable(new)
        with self._lock:
            clash = new.keys() & self._methods.keys()
            if clash:
                names = ", ".join(map(repr, sorted(clash)))
                msg = f"Methods already registered: {names}"
                raise ValueError(msg)
            self._methods = {**self._methods, **new}  # Copy-on-write, see `methods`

    def add_method(self, method: F, *, name: str | None = None) -> F:
        """Register a single callable as an RPC method.

        This method is thread safe. It returns the callable unchanged, so you can also
        use it as a decorator.

        Args:
            method: The callable to register. The server calls it with the `"params"`
                of a request. An array becomes positional arguments. An object becomes
                keyword arguments.
            name: The name that clients use to call it. Defaults to the name given to
                `rpc_method`, and then to the name of the callable itself.

        Returns:
            The same callable, unchanged.

        Raises:
            ValueError: If the name is already registered, or if the server cannot use
                the method (objects that are not callable, coroutines, async generators,
                generators).
        """
        name = name or getattr(method, "__rpc__", None) or method.__name__  # ty: ignore[missing-attribute]
        _reject_unusable({name: method})
        with self._lock:
            if name in self._methods:
                msg = f"Method {name!r} already registered"
                raise ValueError(msg)
            self._methods = {**self._methods, name: method}  # Copy-on-write
        return method

    def remove_method(self, name: str) -> Callable[..., Any]:
        """Remove one RPC method from the registry.

        This method is thread safe. The server answers a later request for that name
        with the -32601 Method not found error.

        Args:
            name: The registry name of the method to remove. It is the name that a
                client calls, and it includes the prefix that `add_object()` added.

        Returns:
            The callable that the name held.

        Raises:
            KeyError: If the name is not registered.
        """
        with self._lock:
            # Look the name up first.
            try:
                method = self._methods[name]
            except KeyError:
                msg = f"Method {name!r} is not registered"
                raise KeyError(msg) from None
            methods = dict(self._methods)
            del methods[name]
            self._methods = methods  # Copy-on-write
        # `_signature` still behaves normally if this races
        with contextlib.suppress(KeyError, TypeError):
            del self._signatures[method]
        return method

    def _signature(self, method: Callable[..., Any]) -> Signature:
        """Return `inspect.signature(method)`, memoized on the callable."""
        cache = self._signatures
        try:
            return cache[method]
        except KeyError:
            signature = cache[method] = inspect.signature(method)
        except TypeError:
            # The callable is unhashable, or it takes no weak reference.
            # An uncached answer is the only option.
            signature = inspect.signature(method)
        return signature

    def _validate_and_execute(self, request: Any) -> tuple[Any, _Id | _Sentinel, bool]:  # noqa: C901, PLR0911, PLR0912
        """Validate a request and run the method that it names.

        Args:
            request: Any decoded JSON value.

        Returns:
            An `(obj, id, error)` tuple:

            - `obj`: the payload to answer with.
            - `id`: the id that the answer is owed to. It is `None` when the request is
              too broken to trust its id, and `_SENTINEL` for a notification.
            - `error`: `True` when `obj` is an error object, `False` when it is a
              result.
        """
        # Validate the "jsonrpc" member
        try:
            if request["jsonrpc"] != "2.0":
                return (
                    _Error.INVALID_REQUEST.with_data(
                        f"Wrong rpc version (got {request['jsonrpc']!r})"
                    ),
                    None,
                    True,
                )
        except KeyError:
            return _Error.INVALID_REQUEST.with_data("Missing 'jsonrpc' key"), None, True
        except TypeError:
            return (
                _Error.INVALID_REQUEST.with_data(
                    f"Not an object (type: {type(request)})"
                ),
                None,
                True,
            )

        # Extract and validate the "id" member
        id = request.get("id", _SENTINEL)  # noqa: A001
        if id is not _SENTINEL and type(id) not in _ID_TYPES:
            return (
                _Error.INVALID_REQUEST.with_data(
                    f"'id' must be a number, string or null (type: {type(id)})"
                ),
                None,
                True,
            )

        # Extract and validate the "method" member
        try:
            method_name = request["method"]
        except KeyError:
            return _Error.INVALID_REQUEST.with_data("Missing 'method' key"), None, True
        if type(method_name) is not str:
            return (
                _Error.INVALID_REQUEST.with_data(
                    f"'method' must be a string (type: {type(method_name)})"
                ),
                None,
                True,
            )

        # Extract and validate the "params" member
        args: Sequence[Any] = ()
        kwargs: dict[str, Any] = _NO_KWARGS
        params = request.get("params", _SENTINEL)
        if params is not _SENTINEL:
            type_params = type(params)
            if type_params is dict:
                kwargs = params
            elif type_params is list:
                args = params
            else:
                return (
                    _Error.INVALID_REQUEST.with_data(
                        f"'params' must be an array or an object (type: {type_params})"
                    ),
                    None,
                    True,
                )

        # Find the method in the registry
        try:
            method = self._methods[method_name]  # Atomic
        except KeyError:
            return _Error.METHOD_NOT_FOUND.body, id, True

        # Call the method and handle the errors
        try:
            try:
                result = method(*args, **kwargs) if kwargs else method(*args)
            except JsonRpcError as e:  # Custom error
                return e.to_dict(), id, True
            except TypeError as e:
                try:  # Check whether invalid params caused it
                    self._signature(method).bind(*args, **kwargs)
                except TypeError:
                    return _Error.INVALID_PARAMS.with_data(str(e)), id, True
                raise
        except Exception as e:
            _LOGGER.exception(
                "RPC Error [id: %s] [method: '%s'] Uncaught exception",
                "notification" if id is _SENTINEL else id,
                method_name,
            )
            return _Error.INTERNAL_ERROR.with_data(str(e)), id, True
        return result, id, False

    def _encode(
        self,
        obj: Any,
        id: _Id = None,  # noqa: A002
        error: bool = True,  # noqa: FBT001 FBT002
    ) -> bytes:
        """Build a response object and serialize it."""
        response = {"jsonrpc": "2.0", "id": id, "error" if error else "result": obj}
        try:
            return self._dumps(response)
        except TypeError as e:
            # The result is not serializable. Answer the same id with an internal error
            # instead. This call recurses only one level deep, because the new payload
            # is a string and the id already survived a JSON decode.
            _LOGGER.exception("RPC Error [id:%s] Unserializable response", id)
            return self._encode(_Error.INTERNAL_ERROR.with_data(str(e)), id)

    def call(self, request: bytes | bytearray | memoryview | str) -> bytes | None:
        """Handle a raw request or a batch request and return the raw response.

        If a method raises an exception that is not a `JsonRpcError`, the server logs it
        with level ERROR and answers the client with -32603 Internal error.

        Args:
            request: The request, as JSON text or as its UTF-8 encoding.

        Returns:
            The encoded response. Returns `None` when `request` is a notification or a
            batch of notifications, meaning the client is owed no answer.
        """
        try:
            decoded = loads(request)
        except ValueError as e:
            return self._encode(_Error.PARSE_ERROR.with_data(str(e)))

        if type(decoded) is list:  # Batch request
            if not decoded:
                return self._encode(_Error.INVALID_REQUEST.with_data("Empty batch"))
            responses: list[Fragment] = []
            for element in decoded:
                obj, id, error = self._validate_and_execute(element)  # noqa: A001
                if id is not _SENTINEL:  # Not a notification
                    # Encode each element, then splice the bytes into the outer array
                    responses.append(Fragment(self._encode(obj, id, error)))
            return self._dumps(responses) if responses else None

        obj, id, error = self._validate_and_execute(decoded)  # noqa: A001
        if id is _SENTINEL:  # A notification is owed no answer
            return None
        return self._encode(obj, id, error)
