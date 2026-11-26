from blastradius.checker.app import SERVICE, CheckerSettings, create_apps
from blastradius.common.serve import run
from blastradius.common.telemetry import setup_tracing


def main() -> None:
    settings = CheckerSettings.from_env()
    provider = setup_tracing(SERVICE, settings.otlp_endpoint)
    app, admin, _ = create_apps(settings, provider=provider)
    run(app, settings.port, admin, settings.admin_port)


if __name__ == "__main__":
    main()
