"""Correlate one approved notification filter with one MCP 2026-07-28 listen request."""
import re


class McpError(ValueError):
    def __init__(self, message, *, status=None, rpc_code=None):
        super().__init__(message)
        self.status, self.rpc_code = status, rpc_code


LISTEN = "subscriptions/listen"
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"
RESOURCE = "resourceSubscriptions"
LISTS = ("tools", "resources", "prompts")
EVENTS = {**{name + "ListChanged": f"notifications/{name}/list_changed" for name in LISTS},
          RESOURCE: "notifications/resources/updated"}
ACKNOWLEDGED = "notifications/subscriptions/acknowledged"


def watch_params(capabilities, name, uri):
    if uri is not None and name is None:
        if (not isinstance(uri, str) or not 1 <= len(uri) <= 2048
                or not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", uri) or not uri.isprintable()
                or any(c.isspace() for c in uri)):
            raise McpError("MCP watch requires an absolute resource URI without whitespace")
        key, wanted = RESOURCE, [uri]
        capability, flag = capabilities.get("resources"), "subscribe"
    elif name in LISTS and uri is None:
        key, wanted = name + "ListChanged", True
        capability, flag = capabilities.get(name), "listChanged"
    else:
        raise McpError("MCP watch needs one resource URI or one tools, resources or prompts list")
    if not isinstance(capability, dict) or capability.get(flag) is not True:
        raise McpError("MCP server did not advertise this notification type")
    return {"notifications": {key: wanted}}


def notification_id(value):
    params = value.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta.get(SUBSCRIPTION_ID) if isinstance(meta, dict) else None


class Subscription:
    """Only a fixed status leaves this object. No notification body is forwarded."""

    def __init__(self, identity, params):
        self.identity = identity
        self.key, self.wanted = next(iter(params["notifications"].items()))
        self.event = EVENTS[self.key]
        self.acknowledged = False
        self.ended = False
        self.status = None

    def notify(self, value):
        if (self.ended or notification_id(value) != self.identity
                or "result" in value or "error" in value):
            raise McpError("MCP subscription envelope or ID mismatch")
        method, params = value["method"], value["params"]
        if not self.acknowledged:
            if method != ACKNOWLEDGED:
                raise McpError("MCP subscription omitted the initial acknowledgement")
            accepted = params.get("notifications")
            if not isinstance(accepted, dict) or set(accepted) - {self.key}:
                raise McpError("MCP subscription returned an unexpected filter")
            self.acknowledged = True
            granted = accepted.get(self.key)
            if not accepted or (granted == [] if self.key == RESOURCE else granted is False):
                self.status = "unsupported"
            elif not (granted == self.wanted if self.key == RESOURCE else granted is True):
                raise McpError("MCP subscription changed its approved filter")
        elif method == "notifications/cancelled" and params.get("requestId") == self.identity:
            self.ended = True
            self.status = self.status or "server_cancelled"
        elif (method != self.event or self.status == "unsupported"
              or self.key == RESOURCE and params.get("uri") != self.wanted[0]):
            raise McpError("MCP notification outside the approved subscription")
        else:
            self.status = "changed"

    def complete(self, result):
        meta = result.get("_meta")
        if (self.ended or not self.acknowledged or result.get("resultType") != "complete"
                or not isinstance(meta, dict) or meta.get(SUBSCRIPTION_ID) != self.identity):
            raise McpError("invalid MCP subscription closure")
        self.ended = True
        self.status = self.status or "ended"

    def report(self):
        if not self.acknowledged:
            raise McpError("MCP subscription was not acknowledged")
        return {"event": self.event, "watch": self.status or "wait_expired", "content_fetched": False}
