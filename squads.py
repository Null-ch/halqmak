ALLOWED_SQUAD_NAMES = {"flow", "usa"}


def squad_options(squads):
    allowed = (squad for squad in squads if squad["name"].casefold() in ALLOWED_SQUAD_NAMES)
    return [
        (squad["uuid"], squad["name"])
        for squad in sorted(allowed, key=lambda squad: squad["name"].casefold())
    ]
