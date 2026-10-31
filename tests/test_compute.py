"""Compute configuration: layers, merge rules, expansion, the target model, and validation."""
import textwrap
from pathlib import Path

import pytest

from acadus_exp import compute
from acadus_exp.compute import Layer, load_config, merge_layers, parse_config

PLAN_EXAMPLE = """
targets:
  laptop:
    host: local
    scheduler: direct
    env: {kind: uv}
  gpu-box:
    host: {ssh: gpu-box}
    workdir: /data/$USER/acadus
    scheduler: direct
    env: {kind: docker, image: ghcr.io/lab/train:2026-10, gpus: all}
  cluster:
    host: {ssh: delftblue}
    workdir: /scratch/$USER/acadus
    code: sync
    setup: ["module load 2025 cuda/12.4"]
    scheduler: {kind: slurm, partition: gpu-a100, time: "04:00:00", gpus: 1}
    env: {kind: apptainer, image: "docker://ghcr.io/lab/train:2026-10", cache: /scratch/$USER/sif}
    data: {data/imagenet: /scratch/shared/imagenet}
default: laptop
"""


def layer(name, text, tmp_path=Path("/x")):
    import yaml
    return Layer(name, tmp_path / f"{name}.yaml", True, yaml.safe_load(textwrap.dedent(text)))


def cfg_from(text, **kw):
    kw.setdefault("environ", {"USER": "me"})
    return parse_config([layer("project", text)], **kw)


def target_problems(cfg, name):
    return [p.message for p in cfg.targets[name].problems]


def errs(cfg, name):
    return [p.message for p in cfg.targets[name].problems if p.is_error]


def one(target_yaml, **kw):
    cfg = cfg_from("targets:\n  t:\n" + textwrap.indent(textwrap.dedent(target_yaml).strip("\n"), "    "), **kw)
    return cfg, cfg.targets["t"]


# --- merge -----------------------------------------------------------------------------------


def test_deep_merge_later_wins_lists_replaced():
    a = layer("user", """
        targets:
          t:
            scheduler: {kind: slurm, partition: a, time: "01:00:00", extra: [--x, --y]}
            setup: [one, two]
    """)
    b = layer("local", """
        targets:
          t:
            scheduler: {partition: b, extra: [--z]}
            setup: [three]
    """)
    merged, origins = merge_layers([a, b])
    assert merged["targets"]["t"]["scheduler"] == {"kind": "slurm", "partition": "b", "time": "01:00:00", "extra": ["--z"]}
    assert merged["targets"]["t"]["setup"] == ["three"]
    assert origins[("targets", "t", "scheduler", "kind")] == "user"
    assert origins[("targets", "t", "scheduler", "partition")] == "local"
    assert origins[("targets", "t", "setup")] == "local"


def test_null_removes_a_key_and_a_subtree():
    a = layer("user", "targets: {t: {workdir: /w, data: {d: /x}, scheduler: {kind: slurm, account: acc}}, u: {host: local}}\ndefault: t\n")
    b = layer("project", "targets: {t: {workdir: null, data: null, scheduler: {account: null}}, u: null}\ndefault: null\n")
    merged, origins = merge_layers([a, b])
    assert merged == {"targets": {"t": {"scheduler": {"kind": "slurm"}}}}
    assert not [k for k in origins if k[:3] == ("targets", "t", "data")]
    assert ("targets", "u") not in origins


def test_null_in_the_first_layer_and_scalar_mapping_swaps():
    a = layer("user", "targets: {t: {workdir: null, scheduler: direct, env: {kind: uv, python: '3.12'}}}\n")
    b = layer("project", "targets: {t: {scheduler: {kind: slurm}, env: bare}}\n")
    merged, _ = merge_layers([a, b])
    assert merged["targets"]["t"] == {"scheduler": {"kind": "slurm"}, "env": "bare"}


def test_a_layer_can_add_targets_and_origins_list_leaves(tmp_path):
    cfg = parse_config([
        layer("user", "targets: {a: {host: local}}\ndefault: a\n"),
        layer("project", "targets: {b: {host: local, workdir: /w}}\n"),
        layer("local", "targets: {a: {workdir: /z, env: {kind: uv}}}\ndefault: b\n"),
    ], environ={"USER": "me"})
    assert list(cfg.targets) == ["a", "b"] and cfg.default == "b"
    assert cfg.origin_of_target("a") == {"env.kind": "local", "host": "user", "workdir": "local"}
    assert cfg.origin_of_target("b") == {"host": "project", "workdir": "project"}


def test_load_layers_from_disk_honours_xdg(tmp_path):
    xdg = tmp_path / "xdg"
    (xdg / "acadus").mkdir(parents=True)
    (xdg / "acadus" / "compute.yaml").write_text("targets: {t: {host: local}}\ndefault: t\n")
    root = tmp_path / "proj"
    (root / ".acadus").mkdir(parents=True)
    (root / ".acadus" / "compute.yaml").write_text("targets: {t: {workdir: /p}}\n")
    (root / ".acadus" / "compute.local.yaml").write_text("targets: {t: {workdir: /l}}\n")
    cfg = load_config(root, environ={"XDG_CONFIG_HOME": str(xdg), "USER": "me"})
    assert [(l.name, l.exists) for l in cfg.layers] == [("user", True), ("project", True), ("local", True)]
    assert cfg.layers[0].path == xdg / "acadus" / "compute.yaml"
    assert cfg.resolve("t").workdir == "/l"


def test_user_layer_defaults_to_dot_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert compute.user_config_path({}) == tmp_path / ".config" / "acadus" / "compute.yaml"
    assert compute.user_config_path({"XDG_CONFIG_HOME": "relative"}) == tmp_path / ".config" / "acadus" / "compute.yaml"


def test_no_project_means_user_layer_only(tmp_path):
    cfg = load_config(None, environ={"XDG_CONFIG_HOME": str(tmp_path)})
    assert [l.name for l in cfg.layers] == ["user"] and cfg.targets == {}


def test_unreadable_layers_are_reported_and_skipped(tmp_path):
    root = tmp_path / "p"
    (root / ".acadus").mkdir(parents=True)
    (root / ".acadus" / "compute.yaml").write_text("targets: [unclosed\n")
    (root / ".acadus" / "compute.local.yaml").write_text("- a list\n")
    cfg = load_config(root, environ={"XDG_CONFIG_HOME": str(tmp_path / "none")})
    msgs = [p.message for p in cfg.problems]
    assert any("Failed to read the project layer" in m for m in msgs)
    assert any("local layer must be a mapping" in m for m in msgs)
    assert all(not l.exists for l in cfg.layers)


def test_empty_layer_file_is_fine(tmp_path):
    root = tmp_path / "p"
    (root / ".acadus").mkdir(parents=True)
    (root / ".acadus" / "compute.yaml").write_text("# nothing yet\n")
    cfg = load_config(root, environ={"XDG_CONFIG_HOME": str(tmp_path / "none")})
    assert cfg.problems == [] and cfg.layers[1].exists


def test_top_level_problems():
    cfg = cfg_from("target: {}\ntargets: {a: {host: local}}\ndefault: nope\n")
    msgs = [p.message for p in cfg.problems]
    assert any("Unknown top-level key 'target' (did you mean 'targets'?)" in m for m in msgs)
    assert any("'default' names the target 'nope'" in m for m in msgs)
    assert [p.message for p in cfg_from("targets: [a]\n").problems] == ["'targets' must be a mapping of target names"]
    assert [p.message for p in cfg_from("targets: {}\ndefault: [a]\n").problems] == ["'default' must be a target name"]


# --- the plan's example ----------------------------------------------------------------------


def test_plan_example_resolves_without_problems():
    cfg = cfg_from(PLAN_EXAMPLE)
    assert cfg.all_problems() == []
    assert cfg.default == "laptop"
    laptop, box, cluster = (cfg.resolve(n) for n in ("laptop", "gpu-box", "cluster"))
    assert laptop.host.kind == "local" and laptop.env.kind == "uv" and laptop.code == "shared" and laptop.workdir is None
    assert box.host.ssh == "gpu-box" and box.code == "sync"
    assert box.workdir == "/data/$USER/acadus"  # remote user unknown: left for the remote shell
    assert box.env.options["image"] == "ghcr.io/lab/train:2026-10" and box.env.options["gpus"] == "all"
    assert cluster.scheduler.options == {"partition": "gpu-a100", "time": "04:00:00", "gpus": 1}
    assert cluster.env.options["cache"] == "/scratch/$USER/sif" and cluster.env.options["nv"] is False
    assert cluster.setup == ("module load 2025 cuda/12.4",)
    assert cluster.data == {"data/imagenet": "/scratch/shared/imagenet"}


def test_to_dict_is_plain_and_json_serializable():
    import json
    cfg = cfg_from(PLAN_EXAMPLE)
    d = cfg.resolve("cluster").to_dict()
    json.dumps(d)
    assert d["host"] == {"kind": "ssh", "ssh": "delftblue"}
    assert d["scheduler"] == {"kind": "slurm", "partition": "gpu-a100", "time": "04:00:00", "gpus": 1}
    assert d["env"]["kind"] == "apptainer" and d["env"]["mounts"] == []


# --- expansion ---------------------------------------------------------------------------------


def test_user_expands_to_the_ssh_user_when_known():
    cfg, e = one("""
        host: {ssh: box, user: remote}
        workdir: /scratch/$USER/a/${USER}
        env: {kind: venv, path: ~/envs/$USER}
    """)
    t = e.target
    assert t.workdir == "/scratch/remote/a/remote"
    assert t.env.options["path"] == "~/envs/remote"


def test_user_from_the_ssh_lookup_and_unknown_stays_for_the_remote_shell():
    _, e = one("host: {ssh: box}\nworkdir: /s/$USER\n", ssh_user=lambda alias: "viaconfig" if alias == "box" else None)
    assert e.target.workdir == "/s/viaconfig"
    _, e = one("host: {ssh: box}\nworkdir: /s/$USER/${USER}\n", ssh_user=lambda alias: None)
    assert e.target.workdir == "/s/$USER/${USER}"


def test_remote_leaves_other_variables_alone_even_if_set_locally():
    _, e = one("host: {ssh: box}\nworkdir: $HOME/x/${SCRATCH}\n", environ={"USER": "me", "HOME": "/Users/me", "SCRATCH": "/local"})
    assert e.target.workdir == "$HOME/x/${SCRATCH}"


def test_local_host_expands_local_variables():
    cfg, e = one("host: local\nworkdir: $HOME/runs/${USER}/$NOPE\n", environ={"USER": "me", "HOME": "/Users/me"})
    assert e.target.workdir == "/Users/me/runs/me/$NOPE"
    warn = [p for p in e.problems if p.severity == "warning"]
    assert len(warn) == 1 and "$NOPE is not set" in warn[0].message


def test_local_user_override_and_fallback():
    _, e = one("host: local\nworkdir: /w/$USER\n", environ={}, local_user="alice")
    assert e.target.workdir == "/w/alice"


def test_shell_fields_and_host_are_never_expanded():
    _, e = one("""
        host: {ssh: box, user: u}
        workdir: /w
        setup: ["export X=$USER", "module load ${FOO}"]
        scheduler: {kind: slurm, extra: ["--output=$HOME/x"]}
        env: {kind: docker, image: i, extra_args: ["-e", "A=$USER"]}
    """)
    t = e.target
    assert t.setup == ("export X=$USER", "module load ${FOO}")
    assert t.scheduler.options["extra"] == ("--output=$HOME/x",)
    assert t.env.options["extra_args"] == ("-e", "A=$USER")


def test_parameter_expansion_forms_are_left_to_the_shell():
    _, e = one("host: {ssh: box}\nworkdir: /w/${X:-def}/$$\n")
    assert e.target.workdir == "/w/${X:-def}/$$"


def test_data_values_expand_keys_do_not():
    _, e = one("host: {ssh: box, user: u}\nworkdir: /w\ndata: {d/x: /shared/$USER/x}\n")
    assert e.target.data == {"d/x": "/shared/u/x"}


# --- validation -----------------------------------------------------------------------------------


def test_defaults_of_a_bare_local_target():
    _, e = one("{}")
    t = e.target
    assert (t.host.kind, t.scheduler.kind, t.env.kind, t.code, t.workdir) == ("local", "direct", "bare", "shared", None)


@pytest.mark.parametrize("body,expect", [
    ("host: remote", "unknown host 'remote'"),
    ("host: ssh", "ssh needs an alias"),
    ("host: [a]", "must be 'local' or a mapping"),
    ("host: {user: me}", "needs 'ssh: ALIAS'"),
    ("host: {ssh: ''}", "is required: the host alias"),
    ("host: {ssh: '-oProxy=x'}", "not a plain host alias"),
    ("host: {ssh: me@box}", "not a plain host alias"),
    ("host: {ssh: a b}", "not a plain host alias"),
    ("host: {ssh: box, user: 'a b'}", "plain account name"),
    ("host: {ssh: box, port: 0}", "from 1 to 65535"),
    ("host: {ssh: box, port: '22'}", "from 1 to 65535"),
    ("host: {ssh: box, ports: 22}", "unknown setting 'ports'"),
    ("host: {kind: carrier}", "unknown host kind"),
    ("scheduler: pbs", "unknown scheduler kind 'pbs'"),
    ("scheduler: {partition: x}", "is required (known: direct, slurm)"),
    ("scheduler: {kind: direct, time: '1'}", "'direct' takes no settings"),
    ("scheduler: {kind: slurm, partiton: x}", "unknown setting 'partiton' (did you mean 'partition'?)"),
    ("scheduler: {kind: slurm, time: 4:00:00}", "quote it"),
    ("scheduler: {kind: slurm, time: '4 hours'}", "not a Slurm time"),
    ("scheduler: {kind: slurm, gpus: many}", "count or TYPE:COUNT"),
    ("scheduler: {kind: slurm, cpus: 0}", "positive integer"),
    ("scheduler: {kind: slurm, mem: lots}", "size such as 32G"),
    ("scheduler: {kind: slurm, partition: 'a b'}", "must not contain spaces"),
    ("scheduler: {kind: slurm, extra: nope}", "list of non-empty strings"),
    ("scheduler: {kind: slurm, gpu_flag: gpu}", "gres (--gres=gpu:N, the default) or gpus"),
    ('scheduler: {kind: slurm, extra: ["--a\\n#SBATCH --b"]}', "without a line break"),
    ("scheduler: {kind: slurm, mem: 1G, mem_per_cpu: 1G}", "cannot both be set"),
    ("scheduler: {kind: slurm, mem_per_cpu: lots}", "size such as 4G"),
    ("scheduler: {kind: slurm, ntasks: 0}", "positive integer"),
    ("env: podiman", "unknown environment kind 'podiman'"),
    ("env: {image: x}", "is required (known:"),
    ("env: docker", "image: is required"),
    ("env: {kind: docker}", "image: is required"),
    ("env: {kind: apptainer}", "image: is required"),
    ("env: {kind: docker, image: 'a b'}", "must not contain spaces"),
    ("env: {kind: docker, image: i, mounts: ['/a']}", "must be SOURCE:/TARGET"),
    ("env: {kind: docker, image: i, mounts: ['/a:b']}", "must be SOURCE:/TARGET"),
    ("env: {kind: docker, image: i, mounts: ['/a:/b:xx']}", "unknown mode"),
    ("env: {kind: docker, image: i, gpus: -1}", "all, a count"),
    ("env: {kind: docker, image: i, extra: [x]}", "unknown setting 'extra'"),
    ("env: {kind: podman, image: i, pull: sometimes}", "missing, always, or never"),
    ("env: {kind: docker, image: i, user: root}", "true, false, or UID"),
    ("env: {kind: conda, name: e, tool: pip}", "conda, mamba, or micromamba"),
    ("env: {kind: apptainer, image: i, nv: true, gpus: false}", "disagree"),
    ("env: {kind: apptainer, image: i, nv: maybe}", "true or false"),
    ("env: {kind: venv}", "path: is required"),
    ("env: {kind: venv, path: p, requirements: /abs}", "project-relative"),
    ("env: {kind: uv, project: ../x}", "project-relative"),
    ("env: {kind: uv, frozen: 1}", "true or false"),
    ("env: {kind: conda}", "exactly one of 'name' and 'prefix'"),
    ("env: {kind: conda, name: a, prefix: /p}", "exactly one"),
    ("env: {kind: conda, name: a, tool: pip}", "conda, mamba, or micromamba"),
    ("env: {kind: modules}", "load: is required"),
    ("env: {kind: modules, load: []}", "load: is required"),
    ("env: {kind: modules, load: [a], inner: {kind: docker, image: i}}", "inside modules"),
    ("env: {kind: modules, load: [a], inner: {kind: modules, load: [b]}}", "cannot nest"),
    ("env: {kind: bare, interpreter: ''}", "non-empty string"),
    ("code: copy", "not one of sync, clone, shared"),
    ("code: sync", "workdir: is required with code: sync"),
    ("code: clone", "workdir: is required with code: clone"),
    ("workdir: ''", "non-empty string"),
    ("setup: [1]", "list of non-empty strings"),
    ("env_vars: {A: secret}", "names only"),
    ("env_vars: [A-B]", "variable names"),
    ("env_vars: A", "variable names"),
    ("data: [a]", "must map project-relative"),
    ("data: {/abs: /x}", "keys must be project-relative"),
    ("data: {../up: /x}", "keys must be project-relative"),
    ("data: {~/x: /x}", "keys must be project-relative"),
    ("data: {a/../../b: /x}", "keys must be project-relative"),
    ("data: {d: ''}", "non-empty path"),
    ("data: {d: relative/path}", "must be absolute"),
    ("code: sync\nworkdir: /w\nshared_path: /x", "only applies with code: shared"),
    ("code: sync\nworkdir: /w\nshared_acknowledged: true", "only applies with code: shared"),
    ("workdr: /x", "unknown setting 'workdr' (did you mean 'workdir'?)"),
    ("environment: {kind: uv}", "(did you mean 'env'?)"),
])
def test_validation_errors(body, expect):
    _, e = one(body)
    msgs = [p.message for p in e.problems if p.is_error]
    assert e.target is None
    assert any(expect in m for m in msgs), msgs
    assert all(m.startswith("Target 't'") for m in msgs)


@pytest.mark.parametrize("body,expect,field", [
    ("host: {ssh: box}\nenv: {kind: uv}", "workdir: is required for an ssh host", "workdir"),
    ("host: {ssh: box}\nworkdir: scratch/x", "relative workdir 'scratch/x' is not allowed on an ssh host", "workdir"),
    ("host: {ssh: box}\nworkdir: /w\ncode: shared", "needs 'shared_path'", "code"),
    ("host: {ssh: box}\nworkdir: /w\nenv: {kind: conda, prefix: envs/x}", "relative path 'envs/x'", "env.prefix"),
    ("host: {ssh: box}\nworkdir: /w\nenv: {kind: apptainer, image: i, cache: sif}", "relative cache folder", "env.cache"),
    ("host: {ssh: box}\nworkdir: /w\ncode: shared\nshared_path: rel", "must be an absolute path", "shared_path"),
])
def test_remote_validation_is_located(body, expect, field):
    _, e = one(body)
    assert e.target is None
    (p,) = [p for p in e.problems if p.is_error]
    assert expect in p.message and p.field == field and p.scope == "t"


@pytest.mark.parametrize("body", [
    "host: {ssh: box}\nworkdir: ~/acadus",
    "host: {ssh: box}\nworkdir: $HOME/acadus",
    "host: {ssh: box}\nworkdir: /w\ncode: shared\nshared_path: /home/me/proj",
    "host: {ssh: box}\nworkdir: /w\ncode: shared\nshared_acknowledged: true",
    "host: {ssh: box}\nworkdir: /w\ncode: clone",
    "host: local\nworkdir: relative/ok\ncode: sync",
    "env: {kind: venv, path: .venv}",
    "env: {kind: uv, python: '3.12', project: sub, frozen: true}",
    "env: {kind: conda, prefix: /opt/c}",
    "env: {kind: apptainer, image: x.sif, nv: true, mounts: ['/a:/b:ro']}",
    "env: {kind: podman, image: i, gpus: 2, mounts: ['vol:/data']}",
    "env: {kind: modules, load: [python/3.12], purge: true, inner: {kind: venv, path: .venv}}",
])
def test_valid_combinations(body):
    _, e = one(body)
    assert [p.message for p in e.problems if p.is_error] == [], body
    assert e.target is not None


def test_modules_defaults_to_a_bare_inner_environment():
    _, e = one("host: {ssh: box}\nworkdir: /w\nenv: {kind: modules, load: [python/3.12]}")
    env = e.target.env
    assert env.inner.kind == "bare" and env.options["load"] == ("python/3.12",)
    assert env.to_dict()["inner"] == {"kind": "bare"}


def test_apptainer_gpus_alias_sets_nv():
    _, e = one("env: {kind: apptainer, image: i, gpus: all}")
    assert e.target.env.options["nv"] is True


def test_warnings_for_allowed_but_conditional_combinations():
    _, e = one("scheduler: {kind: slurm}")
    assert e.target is not None
    assert any("sbatch on this machine" in p.message for p in e.problems if p.severity == "warning")
    _, e = one("host: {ssh: b}\nworkdir: /w\nscheduler: {kind: slurm}\nenv: {kind: docker, image: i}")
    assert any("docker under slurm" in p.message for p in e.problems)
    _, e = one("env: {kind: modules, load: [a]}")
    assert any("`module` command" in p.message for p in e.problems)
    _, e = one("code: shared\nshared_acknowledged: true")
    assert any("no effect on a local host" in p.message for p in e.problems)


def test_user_and_port_in_the_shared_project_file_warn():
    shared = layer("project", "targets: {t: {host: {ssh: box, user: me, port: 2222}, workdir: /w}}\n")
    cfg = parse_config([shared], environ={})
    warns = [p for p in cfg.targets["t"].problems if p.severity == "warning"]
    assert {p.field for p in warns} == {"host.user", "host.port"}
    local = layer("local", "targets: {t: {host: {ssh: box, user: me}, workdir: /w}}\n")
    assert parse_config([local], environ={}).targets["t"].problems == []


def test_plugin_kinds_are_accepted_when_the_registry_offers_them():
    text = "targets: {t: {host: {kind: carrier, speed: 3}, scheduler: {kind: pbs, queue: q}, env: {kind: nix, flake: .}, workdir: /w}}\n"
    cfg = cfg_from(text)
    assert cfg.targets["t"].target is None
    cfg = cfg_from(text, kinds={"host": ("carrier",), "scheduler": ("pbs",), "environment": ("nix",)})
    t = cfg.resolve("t")
    assert t.host.kind == "carrier" and t.host.options["speed"] == 3
    assert t.scheduler.options["queue"] == "q" and t.env.options["flake"] == "."


def test_env_vars_are_names_only_in_the_resolved_target():
    _, e = one("env_vars: [HF_TOKEN, HF_TOKEN, WANDB_API_KEY]")
    assert e.target.env_vars == ("HF_TOKEN", "WANDB_API_KEY")
    assert e.target.to_dict()["env_vars"] == ["HF_TOKEN", "WANDB_API_KEY"]


def test_resolve_raises_for_unknown_and_invalid_targets():
    cfg = cfg_from("targets: {bad: {code: x}, ok: {}}\n")
    with pytest.raises(KeyError):
        cfg.resolve("missing")
    with pytest.raises(ValueError, match="not one of sync"):
        cfg.resolve("bad")
    assert cfg.resolve("ok").name == "ok"


def test_bad_names_and_non_mapping_targets():
    cfg = cfg_from("targets: {'-x': {}, y: 5}\n")
    assert any("names use letters" in m for m in target_problems(cfg, "-x"))
    assert any("must be a mapping" in m for m in target_problems(cfg, "y"))


def test_problem_source_names_the_layer_file(tmp_path):
    root = tmp_path / "p"
    (root / ".acadus").mkdir(parents=True)
    (root / ".acadus" / "compute.yaml").write_text("targets: {t: {code: nope}}\n")
    cfg = load_config(root, environ={"XDG_CONFIG_HOME": str(tmp_path / "none")})
    (p,) = cfg.targets["t"].problems
    assert p.source == str(root / ".acadus" / "compute.yaml") and p.scope == "t" and p.field == "code"


def test_container_pull_user_and_conda_exe_settings():
    _, e = one("env: {kind: podman, image: i, pull: always, user: '1000:100'}")
    assert e.target.env.options["pull"] == "always" and e.target.env.options["user"] == "1000:100"
    _, e = one("env: {kind: docker, image: i, user: false}")
    assert e.target.env.options["user"] == "off" and "pull" not in e.target.env.options
    _, e = one("env: {kind: docker, image: i}")
    assert "user" not in e.target.env.options
    _, e = one("env: {kind: conda, name: e, tool: micromamba, exe: /opt/mm/bin/micromamba}")
    assert e.target.env.options["exe"] == "/opt/mm/bin/micromamba" and e.target.env.options["tool"] == "micromamba"


def test_new_slurm_modules_and_apptainer_settings_are_kept():
    cfg = cfg_from("""
        targets:
          c:
            host: {ssh: box}
            workdir: /w
            scheduler: {kind: slurm, gpus: 1, gpu_flag: gpus, bin_dir: /opt/slurm/bin}
            env: {kind: modules, load: [py], init: /etc/profile.d/lmod.sh}
          d:
            host: {ssh: box}
            workdir: /w
            env: {kind: apptainer, image: x.sif, exe: /opt/apptainer/bin/apptainer}
    """)
    c, d = cfg.targets["c"].target, cfg.targets["d"].target
    assert c.scheduler.options["gpu_flag"] == "gpus" and c.scheduler.options["bin_dir"] == "/opt/slurm/bin"
    assert c.env.options["init"] == "/etc/profile.d/lmod.sh" and d.env.options["exe"] == "/opt/apptainer/bin/apptainer"
