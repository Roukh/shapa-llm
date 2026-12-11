"""One loader in the tests too: the shipped packs plus the packs of one folder, read as private packs."""

from pathlib import Path

from shapa import policypacks
from shapa.guard.facts import KNOWN


def shipped() -> list[str]:
    return sorted(p.stem for p in policypacks.PUBLIC_DIR.glob("*.toml"))


def load_with(directory):
    """The shipped packs and every ``NAME.toml`` of *directory* (a private pack folder, file name = pack name)."""
    extra = sorted(p.stem for p in Path(directory).glob("*.toml"))
    return policypacks.load([*shipped(), *extra], private=directory, known_facts=KNOWN, strict=True)


def name_private_pack(world, *names):
    """Name private packs in the global wiki's policy file: a private pack runs only when ``guard.packs`` lists it
    (the shipped packs run whether it names them or not)."""
    listed = ", ".join(f'"{n}"' for n in names)
    world["policy"].write_text(f"[guard]\npacks = [{listed}]\n", encoding="utf-8")
