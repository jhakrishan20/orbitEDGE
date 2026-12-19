import os

from orbitedge.common.service import Service

DEFAULT_COMPONENT = "oe-ground-gw"


def main() -> int:
    return Service(os.environ.get("OE_COMPONENT", DEFAULT_COMPONENT)).run()


if __name__ == "__main__":
    raise SystemExit(main())
