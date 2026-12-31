def run(app):
    names = [n.strip() for n in app.params["names"].split(",")]
    week = int(app.params["week"])
    name = names[week % len(names)]
    app.log(f"{len(names)} people, week {week}")
    return {"week": week, "makes_the_tea": name}
