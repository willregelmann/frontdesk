"""Where Hermes loads the plugin (docs/interfaces/HOOKS.md). Claude Code never imports this."""


def register(ctx) -> None:
    from .hermes import register as register_with
    register_with(ctx)
