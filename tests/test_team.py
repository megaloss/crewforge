import pytest

from crewforge.team import TeamConfigError, catalog, load_catalog, outcome_instructions, team_instructions

ROLE = "---\ndescription: does things\nmodel: m\ntools: [read_file]\n---\nYou are {name}.\n"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_catalog_lists_every_problem_in_roles_and_teams(tmp_path):
    _write(tmp_path / "roles/coder.md", ROLE.format(name="coder"))
    _write(tmp_path / "roles/broken.md", "---\nmodel: m\ncolour: red\n---\nhi\n")
    _write(tmp_path / "roles/tooly.md", "---\ndescription: d\nmodel: m\ntools: [teleport]\n---\nhi\n")
    _write(tmp_path / "teams/app.yaml", """
purpose: a team
entry: [designer]
roles: [coder, ghost]
loops: {revision: 2}
flow:
  coder:
    outcomes:
      done: {to: reviewer, when: ok}
      FIX: {to: coder, loop: design, when: bad}
""")

    with pytest.raises(TeamConfigError) as err:
        load_catalog(tmp_path / "roles", tmp_path / "teams")

    message = str(err.value)
    for problem in [
        "broken.md: description: Field required",
        "colour: Extra inputs are not permitted",
        "unknown tools ['teleport']",
        "roles/optional: unknown role 'ghost'",
        "entry: 'designer' is not in roles or optional",
        "outcomes.done: outcome names must be UPPER_SNAKE_CASE",
        "outcomes.done: unknown role 'reviewer'",
        "outcomes.FIX: loop 'design' has no limit in 'loops'",
    ]:
        assert problem in message


def test_outcome_instructions_follow_the_roster():
    app = catalog().teams["app"]
    full = outcome_instructions(app, "system_architect", app.roles)
    assert "- OUTCOME: QUESTIONS if you have open questions or push-back (goes to designer)." in full
    assert "Write no outcome line if you only answered a question; your reply then goes to the user." in full

    without_designer = outcome_instructions(app, "system_architect", ["system_architect", "coder"])
    assert "(goes to the user)" in without_designer
    assert outcome_instructions(app, "coder", app.roles) == ""


def test_team_instructions_name_the_team_and_where_written_files_go():
    devops = catalog().teams["devops"]
    text = team_instructions(devops, "k8s_engineer", ["k8s_engineer", "cybersec"])
    assert text.startswith(
        "You are the k8s_engineer in a DevOps team running and changing the organization's platform, "
        "together with cybersec and the user."
    )
    assert "goes to cybersec if you wrote files, otherwise to the user." in text


def test_sandbox_profiles_are_validated_with_the_roles(tmp_path):
    _write(tmp_path / "roles/coder.md", ROLE.format(name="coder"))
    _write(tmp_path / "roles/builder.md", "---\ndescription: d\nmodel: m\ntools: [run_in_podman]\n"
           "sandbox_profiles: [python, cobol]\n---\nhi\n")
    _write(tmp_path / "roles/reader.md", "---\ndescription: d\nmodel: m\ntools: [read_file]\n"
           "sandbox_profiles: [python]\n---\nhi\n")
    _write(tmp_path / "teams/app.yaml", "purpose: p\nentry: [coder]\nroles: [coder]\n")
    _write(tmp_path / "profiles.yaml", """
python: {memory: 512m}
big: {memory: lots, env: {"BAD-NAME": x}, gpu: true}
""")

    with pytest.raises(TeamConfigError) as err:
        load_catalog(tmp_path / "roles", tmp_path / "teams", tmp_path / "profiles.yaml")

    message = str(err.value)
    for problem in [
        "builder.md: unknown sandbox profiles ['cobol']",
        "reader.md: sandbox_profiles needs the run_in_podman tool",
        "big: memory: Value error, expected a size like 512m or 4g",
        "env: Value error, invalid variable names ['BAD-NAME']",
        "gpu: Extra inputs are not permitted",
    ]:
        assert problem in message


def test_without_a_profiles_file_there_is_one_default_profile(tmp_path):
    _write(tmp_path / "roles/coder.md", ROLE.format(name="coder"))
    _write(tmp_path / "teams/app.yaml", "purpose: p\nentry: [coder]\nroles: [coder]\n")
    cat = load_catalog(tmp_path / "roles", tmp_path / "teams", tmp_path / "missing.yaml")
    assert list(cat.profiles) == ["default"] and cat.sandbox_profiles("coder") == ["default"]
