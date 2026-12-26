"""Separate only ordinary Projects delivery; weekly and mention routes stay pinned."""

GUILD = "7000000000000000004"
OLD_CHANNEL = "7000000000000000005"
NEW_CHANNEL = "7000000000000000007"


class ProjectsTransport:
    def __init__(self, request):
        self.request = request

    def send(self, payload, nonce):
        channel = self.request("GET", "/channels/" + NEW_CHANNEL)
        if (channel.get("id"), channel.get("guild_id"), channel.get("type")) != (
            NEW_CHANNEL,
            GUILD,
            0,
        ):
            raise ValueError("Projects destination identity mismatch")
        result = self.request(
            "POST",
            "/channels/" + NEW_CHANNEL + "/messages",
            dict(payload, nonce=nonce, enforce_nonce=True),
        )
        if result.get("channel_id") != NEW_CHANNEL:
            raise ValueError("Projects destination receipt mismatch; outcome unknown")
        return result.get("id")


def configure(worker, config, module, token, request):
    target = config.get("projects_channel_id", OLD_CHANNEL)
    if target == OLD_CHANNEL:
        return
    if target != NEW_CHANNEL:
        raise ValueError("Unapproved Projects channel")
    worker.change_gateway = module.SharedDiscordGateway(
        token,
        request,
        channel_id=NEW_CHANNEL,
        transport=ProjectsTransport(request),
        requires_embeds=True,
    )
