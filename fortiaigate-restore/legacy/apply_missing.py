import re
import restore_config as app

original_compile = app.compile_config
original_preflight = app.Restorer.preflight


def compile_config(raw):
    config = original_compile(raw)

    # Stable names allow existing keys to be recognized.
    key_steps = [
        s for s in config["steps"] if s["kind"] == "create_key"
    ]
    for step, definition in zip(key_steps, raw.get("virtual_keys", [])):
        name = definition["name_prefix"]
        step["body"]["keyName"] = name
        step["ref"] = "virtual-key:" + name

        # Organization/workspace-assigned policies are inherited.
        inherited = {
            p["name"]
            for p in raw.get("policies", [])
            if p.get("apply_to_organization")
            or definition["workspace"] in p.get("workspaces", [])
        }
        step["body"]["policyIds"] = [
            reference
            for reference, name in zip(
                step["body"]["policyIds"],
                definition.get("policies", []),
            )
            if name not in inherited
        ]

    return config


def preflight(self):
    original_preflight(self)
    pending = []

    for step in self.config["steps"]:
        kind = step["kind"]
        existing = None

        if kind == "bind_user":
            continue

        if kind == "provider":
            pid = step["body"]["providerId"]
            existing = next(
                (
                    p for p in app.items(
                        self.read("/api/v1/admin/ai-providers")
                    )
                    if p["providerId"] == pid
                ),
                None,
            )

        elif kind in ("upsert", "create_key"):
            rows = self.read(step["collection"])
            existing = self.find(step, rows)

            # Also recognize keys created by earlier script versions.
            if existing is None and kind == "create_key":
                scope = self.resolve(step["match_scope"])
                pattern = (
                    re.escape(step["body"]["keyName"])
                    + r"-\d{8}-\d{6}-[0-9a-f]{8}"
                )
                existing = next(
                    (
                        row for row in app.items(rows)
                        if re.fullmatch(pattern, row["keyName"])
                        and (row.get("workspace") or {}).get("id")
                        == scope["workspaceId"]
                    ),
                    None,
                )

            if existing is not None:
                self.refs[step["ref"]] = existing[step["id_field"]]

        elif kind == "settings":
            path = step["path"]
            if "/pricing/provider-" in path:
                collection, pid = path.rsplit("/", 1)
                existing = next(
                    (
                        row for row in app.items(self.read(collection))
                        if row["providerId"] == pid
                    ),
                    None,
                )
            else:
                existing = self.read(path)

        if existing is not None:
            print("SKIP existing:", step.get("ref", step.get("name")))
        else:
            pending.append(step)

    self.config["steps"] = pending
    print(f"{len(pending)} missing configuration entries to apply.")


app.compile_config = compile_config
app.Restorer.preflight = preflight

if __name__ == "__main__":
    raise SystemExit(app.main())
