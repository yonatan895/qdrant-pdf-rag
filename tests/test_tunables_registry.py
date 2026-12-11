"""Every site tunable (scripts/airgap/tunables.py) keeps the registry's rules, and every
Settings field has a stated place.

Each test runs over the whole registry, so a new entry needs no test of its own: its
Setting exists with the same default and a Field range that holds the operator range; the
operator tooling and the agent agree on what a text means; unset renders nothing; a set
value reaches exactly the declared pods and changes nothing else; a refused value is refused
at validate, in the mapper and at render by a message that names the key and never the
supplied text; airgap:config lists and bounds it; validate and deploy say what is set."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import annotated_types
import pytest
import yaml
from pydantic import ValidationError
from scripts.airgap import config_tool, operator_keys, tunables

from mainframe_rag.config import Settings
from tests.helpers_airgap import make_bin_tree, system_path

REPO = Path(__file__).resolve().parent.parent
CHART = REPO / "charts" / "mainframe-rag"
AIRGAP = REPO / "scripts" / "airgap"
BASE = {
    "IMAGE_SHA": "a" * 40, "INTERNAL_REGISTRY": "registry.example.internal/mainframe-rag",
    "NAMESPACE": "mainframe-rag", "STORAGE_CLASS": "block", "CORPUS_PVC": "corpus", "EMBED_MODEL": "m",
    "DENSE_DIM": "768", "EMBED_MODEL_REVISION": "rev-1", "EMBED_BASE_URL": "http://embed.example.invalid/v1",
    "OPENWEBUI_ENABLED": "false", "QDRANT_SHARD_NUMBER": "6", "QDRANT_REPLICATION_FACTOR": "3",
    "QDRANT_WRITE_CONSISTENCY_FACTOR": "2", "PATH": "/usr/bin:/bin",
}
ENTRIES = pytest.mark.parametrize("entry", tunables.TUNABLES, ids=lambda entry: entry.name)
NAMES = {entry.name for entry in tunables.TUNABLES}
SUPPLIED = "zz-supplied-text-zz"
# The template whose pod each name in tunables.PODS is, and the rendered object it becomes.
# The agent's env list is the shared template the Deployment (and the site-evaluation CronJob) includes.
POD_TEMPLATES = {"agent": ("_agent-env.tpl", "Deployment/rag-agent"), "ingest": ("ingest-job.yaml", "Job/ingest")}
# A closed choice held apart from the live entries, so that type's parser, message and schema stay
# held whatever the live choices become.
CHOICE = tunables.Tunable("SAMPLE_CHOICE", "enum", "first", ("agent",), "operational", "A sample closed choice.",
                          choices=("first", "second"))


# Texts one list of names refuses beyond what every list refuses, written out per entry.
MORE_REFUSED = {"QUERY_HEBREW_PREFIXES": ["true", "1", "\u05d4\u05d4\u05d4", "\u05d4a"]}


def is_number(entry: tunables.Tunable) -> bool:
    return entry.kind in ("int", "float")


def supplied(entry: tunables.Tunable) -> str:
    """SUPPLIED as text the entry refuses: with blanks for a list of names, which takes it."""
    return SUPPLIED.replace("-", " ") if entry.kind == "str" else SUPPLIED


def ends(entry: tunables.Tunable) -> tuple[tunables.Value, tunables.Value]:
    """The two ends of what the operator may set."""
    if entry.kind == "bool":
        return False, True
    if entry.kind == "enum":
        return entry.choices[0], entry.choices[-1]
    if entry.kind == "str":
        return entry.example, ",".join([entry.example] * entry.most)
    return entry.minimum, entry.maximum  # type: ignore[return-value]


def sample(entry: tunables.Tunable) -> tunables.Value:
    """An accepted value that is not the default; a fraction where the type has one."""
    low, high = ends(entry)
    if entry.kind == "float" and low != high:
        return float(low) + 0.5
    return high if entry.default != high else low


def expectations(entry: tunables.Tunable) -> tuple[dict[str, tunables.Value], list[str]]:
    """(texts the one parsing rule accepts, with their value; texts it refuses). Written
    out per type, apart from the parser: right spellings, near misses, and spellings only
    the agent's own parser would take."""
    low, high = ends(entry)
    words = [SUPPLIED, " ", "True", "FALSE", "yes", "no", "on", "off", " true", "false ", "First", "third", " first"]
    if entry.kind == "bool":
        return {"true": True, "false": False}, [*words, "1", "0", "first"]
    if entry.kind == "enum":
        return {choice: choice for choice in entry.choices}, [*words, "true", "1"]
    if entry.kind == "str":
        longest = ["A" * entry.id_chars] if entry.id_chars else []
        return {low: low, high: high, **{text: text for text in longest}}, [  # type: ignore[dict-item]
            supplied(entry), " ", f"{low},", f",{low}", f"{low},,{low}", f"{low}, {low}", f"{low};{low}",
            f" {low}", f"{low} ", f"{low}\n", ",".join([str(low)] * (entry.most + 1)),
            *[f"{text}A" for text in longest], *MORE_REFUSED.get(entry.name, [])]
    accepted: dict[str, tunables.Value] = {}
    refused = [*words, "true", "first", "1_0", "1e1", "0x10", ".5", "٣", "NaN", "inf", "--1", "9" * 19,
               tunables.shown(low - 1), tunables.shown(high + 1)]  # type: ignore[operator]
    for end in (low, high):
        plain = tunables.shown(end)
        accepted |= {plain: end, f"0{plain}": end}
        refused += [f"+{plain}", f" {plain}", f"{plain} ", f"{plain}\n", f"{plain}e0", f"{plain}.", f"{plain}_0", f"{plain},0"]
        if plain != "0":
            refused.append(f"-{plain}")
        if entry.kind == "float":
            accepted[f"{plain}.0"] = end
        else:
            refused += [f"{plain}.0", f"{plain}.5"]
    if entry.kind == "float":
        refused.append(f"{tunables.shown(high)}.5")
        if low < high:  # type: ignore[operator]
            accepted |= {f"{tunables.shown(low)}.5": low + 0.5, f"{tunables.shown(low)}.25": low + 0.25}  # type: ignore[operator]
    if low <= 0 <= high:  # type: ignore[operator]
        accepted["-0"] = 0
    else:
        refused.append("-0")
    return accepted, refused


def agent_reads(monkeypatch: pytest.MonkeyPatch, entry: tunables.Tunable, text: str) -> object:
    """The Setting as the agent starts with it when its pod holds `text` under the key."""
    with monkeypatch.context() as scoped:
        for other in NAMES:
            scoped.delenv(other, raising=False)
        scoped.setenv(entry.name, text)
        return getattr(Settings(_env_file=None), entry.setting)


def run_tool(script: str, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """One operator script as the bastion runs it (`python3 -I`)."""
    return subprocess.run([sys.executable, "-I", str(AIRGAP / script), *args], env={**BASE, **env}, cwd=REPO,
                          capture_output=True, text=True, check=False)


def helm_template(values: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    assert helm, "pinned Helm is required"
    return subprocess.run([helm, "template", "x", str(CHART), "-f", str(values), *extra],
                          capture_output=True, text=True, check=False)


def render(tmp_path: Path, env: dict[str, str]) -> tuple[str, list[dict]]:
    """(values text, rendered objects) of the mapper then helm for one operator environment."""
    out = tmp_path / "values.yaml"
    done = run_tool("map_values.py", "--out", str(out), env=env)
    assert done.returncode == 0, done.stderr
    shown = helm_template(out)
    assert shown.returncode == 0, shown.stderr
    return out.read_text(encoding="utf-8"), [doc for doc in yaml.safe_load_all(shown.stdout) if doc]


def object_name(doc: dict) -> str:
    return f"{doc['kind']}/{doc['metadata']['name']}"


def containers(doc: dict) -> list[dict]:
    spec = doc.get("spec", {}).get("template", {}).get("spec", {})
    return [*spec.get("initContainers", []), *spec.get("containers", [])]


def without_tunables(docs: list[dict]) -> list[dict]:
    """The objects with every tunable env entry taken out of every container."""
    plain = yaml.safe_load(yaml.safe_dump(docs))
    for doc in plain:
        for container in containers(doc):
            if "env" in container:
                container["env"] = [item for item in container["env"] if item["name"] not in NAMES]
    return plain


def tunable_env(docs: list[dict]) -> dict[str, dict[str, str]]:
    """Per rendered object, the tunable env entries of its containers."""
    found: dict[str, dict[str, str]] = {}
    for doc in docs:
        held = {item["name"]: item["value"] for container in containers(doc)
                for item in container.get("env", []) if item["name"] in NAMES}
        if held:
            found[object_name(doc)] = held
    return found


def test_the_registry_is_well_formed():
    assert len(NAMES) == len(tunables.TUNABLES), "a tunable is declared twice"
    for entry in tunables.TUNABLES:
        assert entry.kind in tunables.KINDS and entry.klass in tunables.CLASSES, entry.name
        assert entry.pods and set(entry.pods) <= set(tunables.PODS) and len(set(entry.pods)) == len(entry.pods)
        assert entry.description.strip() and "\n" not in entry.description, entry.name
        assert (entry.kind == "enum") == bool(entry.choices), entry.name
        assert (entry.kind == "str") == bool(entry.pattern and entry.shape), entry.name
        assert is_number(entry) == (entry.minimum is not None and entry.maximum is not None), entry.name
        if is_number(entry):
            assert entry.minimum <= entry.maximum, entry.name
    # One list: every declaration is an operator key built from it, set in the file or the
    # environment (the Task bridge does not carry it), and none is also written by hand.
    for entry in tunables.TUNABLES:
        key = operator_keys.OPERATOR_KEYS_BY_NAME[entry.name]
        assert key.surfaces == {"shell_snapshot", "example", "preflight", "tunable"}, entry.name
        assert (key.key_type, key.min_value, key.max_value, key.allowed_values, key.description) == (
            entry.kind, entry.minimum, entry.maximum, entry.choices, entry.description)
        assert key.default == (None if entry.unset_means else entry.default)
    assert [key.name for key in operator_keys.OPERATOR_KEYS if "tunable" in key.surfaces] == [
        entry.name for entry in tunables.TUNABLES]
    assert NAMES.isdisjoint(operator_keys.task_bridge_keys())
    assert set(tunables.PODS) == set(POD_TEMPLATES)
    # The pod environment comes from the one block: no template names a key, and the block
    # is included once in each listed pod's template and in no other.
    for path in sorted([*(CHART / "templates").glob("*.yaml"), *(CHART / "templates").glob("*.tpl")]):
        text = path.read_text(encoding="utf-8")
        assert not [name for name in NAMES if f"name: {name}\n" in text], path.name
        pods = [pod for pod, (template, _) in POD_TEMPLATES.items() if template == path.name]
        assert text.count('include "mainframe-rag.tunablesEnv"') == len(pods), path.name
        for pod in pods:
            assert f'include "mainframe-rag.tunablesEnv" (dict "pod" "{pod}" "ctx" $)' in text


@ENTRIES
def test_the_setting_has_the_default_and_its_range_holds_the_operator_range(entry):
    field = Settings.model_fields[entry.setting]
    assert field.default == entry.default and type(field.default) is type(entry.default)
    if not is_number(entry):
        return
    for bound in field.metadata:
        assert not isinstance(bound, annotated_types.Ge) or entry.minimum >= bound.ge
        assert not isinstance(bound, annotated_types.Gt) or entry.minimum > bound.gt
        assert not isinstance(bound, annotated_types.Le) or entry.maximum <= bound.le
        assert not isinstance(bound, annotated_types.Lt) or entry.maximum < bound.lt
    # The default is in the operator range, or the entry says what unset does and no
    # operator value reaches it: a default that means "none" is reachable only by unset.
    assert bool(entry.unset_means) != (entry.minimum <= entry.default <= entry.maximum)


@pytest.mark.parametrize("entry", [*tunables.TUNABLES, CHOICE], ids=lambda entry: entry.name)
def test_one_parsing_rule_takes_the_plain_spelling_and_refuses_every_other_with_the_fixed_message(entry):
    accepted, refused = expectations(entry)
    for text, value in accepted.items():
        assert entry.parse(text) == value and type(entry.parse(text)) is type(entry.default), text
    for text in refused:
        with pytest.raises(ValueError) as caught:
            entry.parse(text)
        assert str(caught.value) == entry.message(), text
    low, high = ends(entry)
    family = {"int": f"an integer from {low} to {high}", "bool": "true/false",
              "enum": "one of " + ", ".join(entry.choices), "str": entry.shape,
              "float": f"a number from {tunables.shown(low)} to {tunables.shown(high)}"}
    # The one dependent range names the key that lifts it (ADR-0017 D6).
    lifted = {"TOOL_RESEARCH_DEADLINE_S": " without TOOL_RESEARCH_SPLUNK_PACED_CHECK=true (1 to 3599 with it)"}
    assert entry.message() == f"{entry.name} must be {family[entry.kind]}{lifted.get(entry.name, '')}"
    assert SUPPLIED not in entry.message()


def test_a_closed_choice_gets_a_closed_schema():
    assert CHOICE.schema() == {"type": "string", "enum": ["first", "second"]}
    assert CHOICE.message() == "SAMPLE_CHOICE must be one of first, second"


def test_the_dense_quantization_key_takes_its_two_forms_and_refuses_any_other_at_validate(tmp_path):
    message = "FAIL: DENSE_QUANTIZATION must be one of scalar_int8, turboquant_bits4\n"
    for text in ("turbo4", "bits4", "int8", "TURBOQUANT_BITS4", "turboquant_bits8"):
        done = run_tool("model_config.py", env={"DENSE_QUANTIZATION": text})
        assert (done.returncode, done.stdout, done.stderr) == (1, "", message), text
    for text in ("scalar_int8", "turboquant_bits4"):
        assert run_tool("model_config.py", env={"DENSE_QUANTIZATION": text}).returncode == 0, text


@ENTRIES
def test_the_tooling_and_the_agent_read_one_text_as_one_value(entry, monkeypatch):
    """Both directions, the ends of the range included: what the tooling accepts the agent
    reads as the same value, from the operator's text and from the pod's; what the agent
    would refuse at start-up the tooling has refused."""
    accepted, refused = expectations(entry)
    agent_refused = 0
    for text in [*accepted, *refused, tunables.shown(sample(entry))]:
        try:
            value = entry.parse(text)
        except ValueError:
            value = None
        try:
            started = agent_reads(monkeypatch, entry, text)
        except ValidationError:
            agent_refused += 1
            assert value is None, f"the agent refuses {text!r}, the tooling took it"
            continue
        if value is not None:
            assert started == value and type(started) is type(value), text
            assert agent_reads(monkeypatch, entry, tunables.shown(value)) == value, text
    assert agent_refused, "no text the agent refuses was tried"
    for end in ends(entry):
        assert entry.parse(tunables.shown(end)) == end == agent_reads(monkeypatch, entry, tunables.shown(end))


def test_unset_writes_no_values_and_no_environment(tmp_path):
    values, docs = render(tmp_path, {})
    assert "tunables" not in values and tunable_env(docs) == {}
    # KEY= is unset, as for every operator key.
    empty, same = render(tmp_path, dict.fromkeys(NAMES, ""))
    assert empty == values and same == docs


def zero_led(value: tunables.Value) -> str:
    """A number with leading zeros, which the one rule takes; any other value as shown."""
    number = isinstance(value, int | float) and not isinstance(value, bool)
    return f"00{tunables.shown(value)}" if number and value >= 0 else tunables.shown(value)  # type: ignore[operator]


@pytest.mark.parametrize(("pick", "spell"), [
    (lambda entry: ends(entry)[0], tunables.shown), (lambda entry: ends(entry)[1], tunables.shown),
    (sample, tunables.shown), (lambda entry: ends(entry)[1], zero_led),
], ids=["lowest", "highest", "sample", "leading zeros"])
def test_set_values_reach_exactly_the_declared_pods_and_change_nothing_else(pick, spell, tmp_path, monkeypatch):
    chosen = {entry.name: pick(entry) for entry in tunables.TUNABLES}
    values, docs = render(tmp_path, {name: spell(value) for name, value in chosen.items()})
    _, plain = render(tmp_path, {})
    assert yaml.safe_load(values)["tunables"] == {
        pod: {entry.name: chosen[entry.name] for entry in tunables.TUNABLES if pod in entry.pods}
        for pod in tunables.PODS}
    # The pod's text is the value in its one plain spelling (0024 renders 24), and the agent
    # reads it back as that value.
    assert tunable_env(docs) == {
        POD_TEMPLATES[pod][1]: {entry.name: tunables.shown(chosen[entry.name])
                                for entry in tunables.TUNABLES if pod in entry.pods}
        for pod in tunables.PODS}
    for entry in tunables.TUNABLES:
        assert agent_reads(monkeypatch, entry, tunables.shown(chosen[entry.name])) == chosen[entry.name]
    assert without_tunables(docs) == plain
    # In name order after the pod's own entries, so a new key never moves an existing one.
    for doc in docs:
        for container in containers(doc):
            held = [item["name"] for item in container.get("env", [])]
            tail = [name for name in held if name in NAMES]
            assert tail == sorted(tail) and held[len(held) - len(tail):] == tail


def test_the_generations_job_gets_no_tunable_and_a_refused_value_still_stops_it(tmp_path):
    out = tmp_path / "generations.yaml"
    env = {entry.name: tunables.shown(sample(entry)) for entry in tunables.TUNABLES}
    done = run_tool("map_values.py", "--out", str(out), "--generations-arg", "list", env=env)
    assert done.returncode == 0, done.stderr
    assert "tunables" not in out.read_text(encoding="utf-8")
    shown = helm_template(out, "--show-only", "templates/ingest-job.yaml")
    assert shown.returncode == 0, shown.stderr
    docs = [doc for doc in yaml.safe_load_all(shown.stdout) if doc]
    assert [object_name(doc) for doc in docs] == ["Job/generations"] and tunable_env(docs) == {}
    out.unlink()
    entry = tunables.TUNABLES[0]
    refused = run_tool("map_values.py", "--out", str(out), "--generations-arg", "list", env={entry.name: SUPPLIED})
    assert refused.returncode == 1 and refused.stderr == f"FAIL: {entry.message()}\n" and not out.exists()


@ENTRIES
def test_a_refused_value_stops_validate_and_the_mapper_before_any_values_file(entry, tmp_path):
    low, high = ends(entry)
    out = tmp_path / "values.yaml"
    others = [tunables.shown(high + 1), tunables.shown(low - 1)] if is_number(entry) else [
        "," if entry.kind == "str" else "1"]
    for text in [supplied(entry), *others]:
        for done in (run_tool("model_config.py", env={entry.name: text}),
                     run_tool("map_values.py", "--out", str(out), env={entry.name: text})):
            assert done.returncode == 1 and done.stderr == f"FAIL: {entry.message()}\n", (text, done.stderr)
            assert done.stdout == "" and not out.exists()
    assert SUPPLIED not in entry.message()
    assert run_tool("model_config.py", env={entry.name: tunables.shown(sample(entry))}).returncode == 0


@ENTRIES
def test_the_chart_refuses_what_the_mapper_would_never_write(entry, tmp_path):
    """Someone who bypasses the mapper is stopped at render: a value outside the range or of
    another type, a key that is not declared and a key under a pod that does not read it."""
    out = tmp_path / "values.yaml"
    assert run_tool("map_values.py", "--out", str(out), env={}).returncode == 0
    pod = entry.pods[0]
    # --set-json takes JSON: a choice is a quoted string.
    good = json.dumps(sample(entry)) if entry.kind in ("enum", "str") else tunables.shown(sample(entry))
    wrong = [f'tunables.{pod}.{entry.name}="{supplied(entry)}"', f"tunables.{pod}.NOT_A_TUNABLE=1",
             f"tunables.not-a-pod.{entry.name}={good}"]
    if is_number(entry):
        wrong += [f"tunables.{pod}.{entry.name}={tunables.shown(entry.maximum + 1)}",
                  f"tunables.{pod}.{entry.name}={tunables.shown(entry.minimum - 1)}"]
    wrong += [f"tunables.{other}.{entry.name}={good}" for other in tunables.PODS if other not in entry.pods]
    for item in wrong:
        done = helm_template(out, "--set-json", item)
        assert done.returncode != 0 and "tunables" in done.stderr, item
    assert helm_template(out, "--set-json", f"tunables.{pod}.{entry.name}={good}").returncode == 0


def test_a_lifted_range_holds_only_while_its_key_is_true():
    """ADR-0017 D6 as decided 2026-12-10: the paced-check record lifts the mode deadline's range
    to the second below the route timeout's ceiling, at validate, in the mapper and in
    airgap:config check; without it the range and its message are the entry's own."""
    entry = tunables.BY_NAME["TOOL_RESEARCH_DEADLINE_S"]
    assert (entry.lifted_by, entry.lifted_maximum) == ("TOOL_RESEARCH_SPLUNK_PACED_CHECK", 3599)
    paced = {"TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true", "ROUTE_TIMEOUT_S": "3600"}
    assert tunables.effective({**paced, entry.name: "3599"})["tool_research_deadline_s"] == 3599
    lifted = f"{entry.name} must be a number from 1 to 3599 with TOOL_RESEARCH_SPLUNK_PACED_CHECK=true"
    unlifted = (f"{entry.name} must be a number from 1 to 299 without TOOL_RESEARCH_SPLUNK_PACED_CHECK=true "
                "(1 to 3599 with it)")
    assert entry.message() == unlifted
    for values, message in [({entry.name: "300"}, unlifted),
                            ({**paced, "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "TRUE", entry.name: "3600"}, lifted),
                            ({**paced, entry.name: "3599.5"}, lifted)]:
        with pytest.raises(ValueError) as caught:
            tunables.effective(values)
        assert str(caught.value) == message, values
        errors, _ = config_tool.check_config({**BASE, **values})
        assert message in errors, values
    errors, _ = config_tool.check_config({**BASE, **paced, entry.name: "3599"})
    assert not [error for error in errors if entry.name in error]


def test_airgap_config_lists_and_bounds_every_tunable_from_the_registry(tmp_path):
    shown = config_tool.render_show({}, cli_keys=set())
    assert f"[{tunables.SECTION}]" in shown
    for entry in tunables.TUNABLES:
        default = "<unset>" if entry.unset_means else tunables.shown(entry.default)
        assert f"  {entry.name} = {default}  [default]\n" in shown
    chosen = {entry.name: tunables.shown(sample(entry)) for entry in tunables.TUNABLES}
    shown = config_tool.render_show(chosen, cli_keys=set(chosen))
    for name, text in chosen.items():
        assert f"  {name} = {text}  [set (env)]\n" in shown
    errors, _ = config_tool.check_config({**BASE, **chosen})
    assert not [error for error in errors if any(name in error for name in NAMES)]
    # One message per refused key, the registry's own, with the looser spellings of the
    # older keys ("1" for a boolean) refused too.
    refused = {entry.name: "1" if entry.kind == "bool" else supplied(entry) for entry in tunables.TUNABLES}
    errors, _ = config_tool.check_config({**BASE, **refused})
    assert [error for error in errors if any(name in error for name in NAMES)] == [
entry.message() for entry in tunables.TUNABLES]
    assert SUPPLIED not in "\n".join(errors)
    # A key in the operator file is known, not an "unknown key".
    env_file = tmp_path / "airgap.env"
    env_file.write_text("".join(f"{name}={text}\n" for name, text in chosen.items()), encoding="utf-8")
    errors, _ = config_tool.check_config({**BASE, **chosen}, env_file=env_file)
    assert not [error for error in errors if "unknown key" in error]


def test_what_is_set_is_described_and_measured_keys_away_from_the_default_are_named():
    assert tunables.describe({}) == [] and tunables.off_baseline({}) == []
    assert tunables.describe(dict.fromkeys(NAMES, "")) == []
    assert run_tool("tunables.py", "--describe", "==> ", env={}).stdout == ""
    measured = [entry for entry in tunables.TUNABLES if entry.klass == "measured"]
    operational = [entry for entry in tunables.TUNABLES if entry.klass == "operational"]
    assert measured and operational
    # At its default a measured key is set and not named; an operational key is never named.
    at_default = {entry.name: tunables.shown(entry.default) for entry in measured}
    moved = {entry.name: tunables.shown(sample(entry)) for entry in tunables.TUNABLES}
    assert tunables.off_baseline({**at_default, **{entry.name: moved[entry.name] for entry in operational}}) == []
    assert tunables.off_baseline(moved) == sorted(entry.name for entry in measured)
    one = measured[0]
    assert tunables.describe({one.name: at_default[one.name]}) == [f"Site tunables set: {one.name}={at_default[one.name]}"]
    done = run_tool("tunables.py", "--describe", "==> ", env=moved)
    assert done.returncode == 0 and done.stderr == ""
    assert done.stdout == (
        "==> Site tunables set: " + ", ".join(f"{name}={moved[name]}" for name in sorted(moved)) + "\n"
        "==> Measured site tunables away from their default: " + ", ".join(sorted(entry.name for entry in measured))
        + " (not the configuration the release was evaluated with)\n")
    # A refused value is shown nowhere.
    done = run_tool("tunables.py", "--describe", "==> ", env={**moved, one.name: SUPPLIED})
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"FAIL: {one.message()}\n")


def test_effective_gives_every_tunable_setting_as_the_pods_will_hold_it():
    assert tunables.effective({}) == {entry.setting: entry.default for entry in tunables.TUNABLES}
    assert tunables.effective({}) == {entry.setting: Settings.model_fields[entry.setting].default
                                      for entry in tunables.TUNABLES}
    moved = {entry.name: sample(entry) for entry in tunables.TUNABLES}
    assert tunables.effective({name: tunables.shown(value) for name, value in moved.items()}) == {
        name.lower(): value for name, value in moved.items()}
    with pytest.raises(ValueError, match="must be"):
        tunables.effective({tunables.TUNABLES[0].name: SUPPLIED})


def _stage(tmp_path: Path, script: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """One stage script in a hermetic copy of the operator scripts, dry run, tools stubbed."""
    if not (tmp_path / "scripts").exists():
        make_bin_tree(tmp_path, sorted(path.name for path in AIRGAP.glob("*.sh")))
        (tmp_path / "empty.env").write_text("", encoding="utf-8")
        shutil.copy(REPO / "charts/qdrant-openshift.values.yaml", tmp_path / "charts")
    return subprocess.run(["sh", str(tmp_path / "scripts/airgap" / script), *args], cwd=tmp_path, check=False,
                          env={"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(tmp_path / "empty.env"),
                               "AIRGAP_DRYRUN": "1", **env},
                          capture_output=True, text=True)


def _config_show(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return _stage(tmp_path, "config.sh", "show", **env)


def _not_carried(entry: tunables.Tunable) -> str:
    return (f"FAIL: {entry.name} is a site tunable, which the task command line does not carry: "
            "set it in the operator file (airgap.env) or the environment\n")


def test_a_tunable_named_on_the_task_command_line_is_refused_not_dropped(tmp_path):
    """The runner wrapper passes the names of the KEY=value arguments it saw. Every stage
    refuses a tunable among them in the first check it makes (the one that refuses retired
    keys), and airgap:config before it prints anything."""
    plain = _config_show(tmp_path)
    assert plain.returncode == 0 and plain.stderr == ""
    # Names the Task bridge carries, and names that are no operator key, pass.
    carried = _config_show(tmp_path, **{tunables.TASK_VARIABLES_ENV: "NAMESPACE PY OUT"})
    assert (carried.returncode, carried.stdout, carried.stderr) == (0, plain.stdout, "")
    for entry in tunables.TUNABLES:
        for command in ("show", "check"):
            done = _stage(tmp_path, "config.sh", command, **{tunables.TASK_VARIABLES_ENV: f"NAMESPACE {entry.name}"})
            assert (done.returncode, done.stdout, done.stderr) == (1, "", _not_carried(entry)), command
    # Every stage, the ones that read no tunable included: none runs without the key.
    stages = sorted(path.name for path in AIRGAP.glob("*.sh")
                    if "refuse_retired_keys" in path.read_text(encoding="utf-8")
                    or "enforce_product_rules" in path.read_text(encoding="utf-8"))
    stages.remove("common.sh")
    assert {"validate.sh", "deploy.sh", "ingest.sh", "generations.sh", "pipeline.sh", "smoke.sh", "pack.sh",
            "load.sh"} <= set(stages)
    entry = tunables.BY_NAME["HTTP_CONNECT_RETRIES"]
    for stage in stages:
        # generations.sh reads its command first; the others take none.
        args = ("list",) if stage == "generations.sh" else ()
        done = _stage(tmp_path, stage, *args, **{tunables.TASK_VARIABLES_ENV: f"NAMESPACE {entry.name}"})
        # The proof ends every refusal with its own fixed line naming where it stopped.
        closing = "NOT PROVED: stopped at the inputs (before any check)\n" if stage == "prove.sh" else ""
        assert (done.returncode, done.stdout, done.stderr) == (1, "", _not_carried(entry) + closing), stage
    # The same key from the environment or the operator file is honoured.
    entry = tunables.BY_NAME["HTTP_CONNECT_RETRIES"]
    text = tunables.shown(sample(entry))
    assert f"  {entry.name} = {text}  [set (env)]\n" in _config_show(tmp_path, **{entry.name: text}).stdout
    # Text that is no key name is never printed back.
    odd = _config_show(tmp_path, **{tunables.TASK_VARIABLES_ENV: f"{SUPPLIED} * $(id)"})
    assert (odd.returncode, odd.stdout, odd.stderr) == (0, plain.stdout, "")


def test_the_runner_wrapper_refuses_a_tunable_given_as_a_task_variable(tmp_path):
    """Through scripts/tools/run-task.sh and the pinned runner, as an operator types it:
    KEY=value for a tunable stops the stage with the fixed message, which shows no value,
    where Task alone would run without the key. The operator file and the environment
    carry it, and a key the bridge carries still crosses."""
    env_file = tmp_path / "task.env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in BASE.items() if key != "PATH"), encoding="utf-8")

    def show(*variables: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["sh", "scripts/tools/run-task.sh", "airgap:config", f"AIRGAP_ENV={env_file}",
                               *variables, "--", "show"], cwd=REPO, env={**os.environ, **env},
                              capture_output=True, text=True, check=False)

    for entry in tunables.TUNABLES:
        done = show("NAMESPACE=cli-task-ns", f"{entry.name}={SUPPLIED}")
        said = done.stdout + done.stderr
        assert done.returncode != 0, entry.name
        assert _not_carried(entry) in said
        assert SUPPLIED not in said and "NAMESPACE = " not in said
    entry = tunables.BY_NAME["HTTP_CONNECT_RETRIES"]
    text = tunables.shown(sample(entry))
    # The next ordinary invocation runs; a name left in the environment by an outer call is not trusted.
    crossed = show("NAMESPACE=cli-task-ns", **{entry.name: text, tunables.TASK_VARIABLES_ENV: entry.name})
    assert crossed.returncode == 0, crossed.stdout + crossed.stderr
    assert "  NAMESPACE = cli-task-ns  [set (env)]\n" in crossed.stdout
    assert f"  {entry.name} = {text}  [set (env)]\n" in crossed.stdout
    env_file.write_text(env_file.read_text(encoding="utf-8") + f"{entry.name}={text}\n", encoding="utf-8")
    assert f"  {entry.name} = {text}  [set (file)]\n" in show().stdout


def test_write_regenerates_what_an_entry_owns_and_check_fails_on_drift(tmp_path):
    for relative in ("scripts/airgap/common.sh", "airgap.env.example", "charts/mainframe-rag/values.schema.json",
                     "taskfiles/airgap.yml", "tests/fixtures/extension-surface.json"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / relative, tmp_path / relative)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert operator_keys.check_sync(tmp_path) == []
    operator_keys.write_generated(tmp_path)
    assert {path: path.read_bytes() for path in before} == before, "the committed regions are not what --write gives"
    example = tmp_path / "airgap.env.example"
    schema = tmp_path / "charts/mainframe-rag/values.schema.json"
    entry = next(item for item in tunables.TUNABLES if is_number(item))
    example.write_text(example.read_text(encoding="utf-8").replace(
        f"# {entry.name}=", f"# {entry.name}=9", 1), encoding="utf-8")
    schema.write_text(schema.read_text(encoding="utf-8").replace(
        f'"{entry.name}": {{"type"', f'"{entry.name}": {{"description": "edited", "type"', 1), encoding="utf-8")
    findings = operator_keys.check_sync(tmp_path)
    assert len(findings) == 2 and all("run operator_keys.py --write" in finding for finding in findings), findings
    # A new entry needs two generators; each drift line names both, in the order to run them.
    assert all(finding.endswith(" (run operator_keys.py --write, then scripts/extension_surface.py --write)")
               for finding in findings), findings
    operator_keys.write_generated(tmp_path)
    assert {path: path.read_bytes() for path in before} == before
    # What --write does not regenerate is the key fixture: its drift line names its own generator.
    fixture = tmp_path / "tests/fixtures/extension-surface.json"
    surface = json.loads(fixture.read_text(encoding="utf-8"))
    surface["current"]["airgap_env_keys"].remove(entry.name)
    fixture.write_text(json.dumps(surface), encoding="utf-8")
    operator_keys.write_generated(tmp_path)
    findings = operator_keys.check_sync(tmp_path)
    assert len(findings) == 1 and entry.name in findings[0], findings
    assert findings[0].endswith(" (run scripts/extension_surface.py --write)"), findings


def test_the_zos_read_timeout_never_goes_below_the_bridges_copy():
    """The bridge keeps its own copy of the agent's call timeout and holds its spool stream
    time below it, so the operator range starts at that copy: the key may only raise it."""
    from mainframe_rag.mcp import bridge

    entry = tunables.BY_NAME["ZOWE_MCP_TIMEOUT_S"]
    assert entry.minimum == entry.default == bridge.AGENT_CALL_TIMEOUT_DEFAULT_S


# Every Settings field has one stated place: an operator key written by hand, a tunable,
# or a row here with a class and a reason. A new Setting is one name added to a row (or a
# new row); a Setting that gets a key or an entry loses its name here.
#   wiring      set by the chart or a Secret reference, never typed by an operator as a value
#   not viable  a key would change stored data, hold unbounded text or switch a guard off
#               (one exception, tunables.py: STATE_OF_PLAY_ZOS_STRIP_ENABLED)
#   pending     viable and not keyed yet; the row says its class
UNKEYED: dict[tuple[str, str], tuple[str, ...]] = {
    ("wiring", "set by the chart from the deployment's structure or from another key"): (
        "qdrant_url", "qdrant_snapshots_dir", "feedback_url", "feedback_store_path",
        "ingest_parse_tmp_dir", "bm25_cache_dir", "zowe_mcp_enabled", "zowe_mcp_base_url",
        "zowe_mcp_dry_run", "context_cache_path", "tool_research_splunk_url", "tool_research_gitlab_url",
    ),
    ("wiring", "a secret: the chart wires a Secret reference, never a value"): (
        "qdrant_api_key", "feedback_api_key", "feedback_service_token", "zowe_mcp_auth_token",
        "zowe_mcp_pipe_secret", "tool_research_entry_secret", "embed_api_key", "llm_api_key", "rerank_api_key",
        "context_llm_api_key",
    ),
    ("not viable", "stored content or the identity of what is stored; changing it needs a re-embed"): (
        "qdrant_collection", "bm25_model", "bm25_weights_revision", "context_max_chars",
    ),
    ("not viable", "free text tied to the embedding model; no range can bound it"): (
        "dense_query_prefix",
    ),
    ("not viable", "a guard: hash mode never runs in production"): (
        "allow_hash_mode",
    ),
    ("pending", "operational; gets an entry in a later slice"): (
        "qdrant_timeout_s", "answer_timeout_s", "query_max_chars", "llm_token_safety_margin",
        "llm_tokenize_timeout_s", "chat_max_body_chars", "chat_image_types", "chat_image_read_max_tokens",
        "chat_image_read_max_chars", "chat_image_read_timeout_s", "feedback_queue_size",
        "feedback_timeout_s", "feedback_drain_timeout_s", "feedback_purge_first_delay_s",
        "feedback_purge_interval_s", "ingest_max_pdf_bytes", "ingest_max_doc_pages",
        "ingest_max_doc_chunks", "http_max_connections", "http_max_keepalive_connections",
        "health_qdrant_timeout_s", "health_embed_timeout_s", "health_rerank_timeout_s",
        "health_rerank_ttl_s", "representation_cache_ttl_s", "log_level", "otel_sample_ratio",
        "otel_export_queue_size", "otel_export_timeout_ms", "batch_size", "ingest_upsert_streams",
        "ingest_scan_page_size", "ingest_copy_request_bytes", "ingest_bulk_load", "rerank_batch_size",
        "rerank_timeout_s", "zowe_mcp_max_bytes", "evidence_max_bytes", "evidence_timeout_s",
        "context_llm_timeout_s",
    ),
    ("pending", "measured; gets an entry in a later slice"): (
        "prompt_max_context_chars", "prompt_max_context_chars_complex", "prompt_max_chunk_chars",
        "prompt_max_chunk_chars_complex", "splunk_context_max_chars", "prompt_order",
        "acronym_expansion_enabled", "comparative_split_enabled", "diagnostic_dualpath_enabled", "rrf_k",
        "dense_hnsw_ef", "dense_quant_rescore", "dense_quant_oversampling", "rrf_weight_dense_nl",
        "rrf_weight_sparse_nl", "rrf_weight_dense_identifier", "rrf_weight_sparse_identifier",
        "rrf_sparse_boost_syntax", "rrf_sparse_boost_table", "retrieve_max_chunks_per_page",
        "llm_temperature", "llm_max_chunk_tokens_narrative", "rerank_candidates", "rerank_fusion_alpha",
    ),
}


def test_every_settings_field_is_an_operator_key_a_tunable_or_listed_with_a_class_and_a_reason():
    hand_written = [key for key in operator_keys.OPERATOR_KEYS if "tunable" not in key.surfaces]
    env_names = {key.name for key in hand_written} | {name for key in hand_written for name in key.chart_env}
    fields = set(Settings.model_fields)
    keyed = {field for field in fields if field.upper() in env_names}
    declared = {entry.setting for entry in tunables.TUNABLES}
    listed = [field for row in UNKEYED.values() for field in row]
    assert all(klass in ("wiring", "not viable", "pending") and reason.strip() for klass, reason in UNKEYED)
    assert len(listed) == len(set(listed)), "a Settings field is listed twice"
    assert declared <= fields, "a tunable names no Settings field"
    assert set(listed) <= fields, sorted(set(listed) - fields)
    # Exactly one place each: nothing unclassified, nothing in two places.
    assert not keyed & declared, sorted(keyed & declared)
    assert not keyed & set(listed), sorted(keyed & set(listed))
    assert not declared & set(listed), sorted(declared & set(listed))
    assert fields == keyed | declared | set(listed), sorted(fields - keyed - declared - set(listed))
