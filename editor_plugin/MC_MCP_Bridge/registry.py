# -*- coding: utf-8 -*-
"""
Typed HandlerRegistry and Batch Executor (Python 3.6+ compatible).

Fixes applied:
- Validates params_schema `required` fields and basic JSON types before invoking handlers
  so missing/invalid parameters return clean JSON-RPC -32602 instead of raw KeyError.
"""

import time
import traceback


MAX_BATCH_SIZE = 100


class ActionError(RuntimeError):
    """Structured error returned to the MCP client."""

    def __init__(self, message, code=-32000, data=None):
        super(ActionError, self).__init__(message)
        self.message = message
        self.code = int(code)
        self.data = data


def _check_json_type(value, expected_type):
    if value is None:
        return True
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return True


def validate_params_against_schema(action_name, params, schema):
    if not isinstance(params, dict):
        raise ActionError("Action '%s' params must be a JSON object" % action_name, code=-32602)
    if not isinstance(schema, dict):
        return

    required = schema.get("required") or []
    for key in required:
        if key not in params or params[key] is None:
            raise ActionError(
                "Action '%s' missing required parameter '%s'" % (action_name, key),
                code=-32602,
            )

    props = schema.get("properties") or {}
    for key, val in params.items():
        prop_schema = props.get(key)
        if not isinstance(prop_schema, dict):
            continue
        expected_type = prop_schema.get("type")
        if expected_type and val is not None and not _check_json_type(val, expected_type):
            raise ActionError(
                "Action '%s' parameter '%s' expected type '%s', got '%s'"
                % (action_name, key, expected_type, type(val).__name__),
                code=-32602,
            )
        if expected_type == "array" and isinstance(val, list):
            items_schema = prop_schema.get("items")
            if isinstance(items_schema, dict):
                item_type = items_schema.get("type")
                if item_type:
                    for idx, elem in enumerate(val):
                        if not _check_json_type(elem, item_type):
                            raise ActionError(
                                "Action '%s' parameter '%s[%d]' expected type '%s', got '%s'"
                                % (action_name, key, idx, item_type, type(elem).__name__),
                                code=-32602,
                            )
        enum_vals = prop_schema.get("enum")
        if enum_vals is not None and val is not None and val not in enum_vals:
            raise ActionError(
                "Action '%s' parameter '%s' value %r not in allowed values %r"
                % (action_name, key, val, enum_vals),
                code=-32602,
            )


class HandlerSpec(object):
    def __init__(
        self,
        name,
        fn,
        description="",
        category="general",
        params_schema=None,
        mutates=False,
        main_thread=True,
        allow_in_batch=True,
    ):
        self.name = name
        self.fn = fn
        self.description = description
        self.category = category
        self.params_schema = params_schema or {"type": "object", "properties": {}}
        self.mutates = bool(mutates)
        self.main_thread = bool(main_thread)
        self.allow_in_batch = bool(allow_in_batch)

    def to_dict(self):
        return {
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "mutates": self.mutates,
            "main_thread": self.main_thread,
            "allow_in_batch": self.allow_in_batch,
            "params_schema": self.params_schema,
        }


class HandlerRegistry(object):
    """Central registry for all editor bridge actions."""

    def __init__(self, dispatcher=None, undo_macro_provider=None):
        self._handlers = {}
        self._dispatcher = dispatcher
        self._undo_macro_provider = undo_macro_provider
        self._register_builtin_meta_handlers()

    def register(
        self,
        name,
        description="",
        category="general",
        params_schema=None,
        mutates=False,
        main_thread=True,
        allow_in_batch=True,
    ):
        def decorator(fn):
            spec = HandlerSpec(
                name=name,
                fn=fn,
                description=description,
                category=category,
                params_schema=params_schema,
                mutates=mutates,
                main_thread=main_thread,
                allow_in_batch=allow_in_batch,
            )
            self._handlers[name] = spec
            return fn

        return decorator

    def get(self, name):
        return self._handlers.get(name)

    def names(self):
        return sorted(self._handlers.keys())

    def categories(self):
        cats = {}
        for spec in self._handlers.values():
            cats.setdefault(spec.category, []).append(spec.name)
        return {k: sorted(v) for k, v in sorted(cats.items())}

    def dispatch(self, method, params=None, timeout=30.0):
        spec = self._handlers.get(method)
        if spec is None:
            raise ActionError("Unknown action: %s" % method, code=-32601)

        if params is None:
            params = {}
        validate_params_against_schema(method, params, spec.params_schema)

        def _run():
            return spec.fn(params)

        if spec.main_thread and self._dispatcher is not None:
            return self._dispatcher.invoke(_run, timeout=timeout)
        return _run()

    def _register_builtin_meta_handlers(self):
        @self.register(
            name="get_bridge_capabilities",
            description="Return protocol version, capabilities, categories, and registered action count.",
            category="meta",
            params_schema={"type": "object", "properties": {}},
            mutates=False,
            main_thread=False,
            allow_in_batch=False,
        )
        def _get_capabilities(params):
            from . import PROTOCOL_VERSION, __version__

            return {
                "bridge": "mc-editor-mcp-bridge",
                "bridge_version": __version__,
                "protocol_version": PROTOCOL_VERSION,
                "action_count": len(self._handlers),
                "categories": self.categories(),
                "capabilities": [
                    "jsonrpc_http",
                    "jsonrpc_websocket",
                    "bearer_session_token",
                    "origin_guard",
                    "main_thread_dispatch",
                    "schema_validation",
                    "batch_execute",
                    "undo_macro",
                    "viewport_screenshot",
                    "sunshine_rpc_async_await",
                    "editor_introspection",
                ],
            }

        @self.register(
            name="list_actions",
            description="List all registered editor actions with schemas and categories.",
            category="meta",
            params_schema={
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                },
            },
            mutates=False,
            main_thread=False,
            allow_in_batch=False,
        )
        def _list_actions(params):
            cat_filter = params.get("category")
            items = []
            for name in self.names():
                spec = self._handlers[name]
                if cat_filter and spec.category != cat_filter:
                    continue
                items.append(spec.to_dict())
            return {
                "count": len(items),
                "actions": items,
            }

        @self.register(
            name="batch_execute",
            description="Execute a list of actions sequentially on the main thread, optionally grouped in one undo macro.",
            category="meta",
            params_schema={
                "type": "object",
                "properties": {
                    "operations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "action": {"type": "string"},
                                "params": {"type": "object"},
                            },
                            "required": ["action"],
                        },
                    },
                    "stop_on_error": {"type": "boolean"},
                    "undo_label": {"type": "string"},
                },
                "required": ["operations"],
            },
            mutates=True,
            main_thread=True,
            allow_in_batch=False,
        )
        def _batch_execute(params):
            ops = params.get("operations")
            if not isinstance(ops, list) or not ops:
                raise ActionError("operations must be a non-empty list", code=-32602)
            if len(ops) > MAX_BATCH_SIZE:
                raise ActionError(
                    "Batch size %d exceeds maximum of %d" % (len(ops), MAX_BATCH_SIZE),
                    code=-32602,
                )

            stop_on_error = bool(params.get("stop_on_error", True))
            undo_label = str(params.get("undo_label") or "MCP Batch")

            specs = []
            for idx, item in enumerate(ops):
                if not isinstance(item, dict) or not item.get("action"):
                    raise ActionError(
                        "Batch entry %d missing required 'action' field" % idx,
                        code=-32602,
                    )
                action_name = str(item["action"])
                spec = self._handlers.get(action_name)
                if spec is None:
                    raise ActionError(
                        "Batch entry %d references unknown action: %s" % (idx, action_name),
                        code=-32601,
                    )
                if not spec.allow_in_batch:
                    raise ActionError(
                        "Action '%s' cannot run inside a batch" % action_name,
                        code=-32602,
                    )
                op_params = item.get("params")
                if op_params is None:
                    op_params = {}
                validate_params_against_schema(action_name, op_params, spec.params_schema)
                specs.append((action_name, spec, op_params))

            undo_stack = None
            macro_opened = False
            any_mutates = any(spec.mutates for _, spec, _ in specs)
            if any_mutates and self._undo_macro_provider is not None:
                try:
                    undo_stack = self._undo_macro_provider()
                    if undo_stack is not None and hasattr(undo_stack, "beginMacro"):
                        undo_stack.beginMacro(undo_label)
                        macro_opened = True
                except Exception:
                    macro_opened = False

            results = []
            failed_count = 0
            started = time.time()
            try:
                for idx, (action_name, spec, op_params) in enumerate(specs):
                    step_start = time.time()
                    try:
                        res = spec.fn(op_params)
                        results.append(
                            {
                                "index": idx,
                                "action": action_name,
                                "ok": True,
                                "result": res,
                                "elapsed_ms": int((time.time() - step_start) * 1000),
                            }
                        )
                    except ActionError as exc:
                        failed_count += 1
                        results.append(
                            {
                                "index": idx,
                                "action": action_name,
                                "ok": False,
                                "error": {
                                    "code": exc.code,
                                    "message": exc.message,
                                    "data": exc.data,
                                },
                                "elapsed_ms": int((time.time() - step_start) * 1000),
                            }
                        )
                        if stop_on_error:
                            break
                    except Exception as exc:
                        failed_count += 1
                        results.append(
                            {
                                "index": idx,
                                "action": action_name,
                                "ok": False,
                                "error": {
                                    "code": -32000,
                                    "message": str(exc),
                                    "traceback": traceback.format_exc(),
                                },
                                "elapsed_ms": int((time.time() - step_start) * 1000),
                            }
                        )
                        if stop_on_error:
                            break
            finally:
                if macro_opened and undo_stack is not None:
                    try:
                        undo_stack.endMacro()
                    except Exception:
                        pass

            return {
                "ok": failed_count == 0,
                "total": len(specs),
                "executed": len(results),
                "failed": failed_count,
                "undo_grouped": macro_opened,
                "elapsed_ms": int((time.time() - started) * 1000),
                "results": results,
            }
