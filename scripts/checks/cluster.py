"""Per-worktree cluster adapters, invoked only through the Justfile."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import chart

ROOT = Path(__file__).resolve().parents[2]
KIND_NODE = (
    "kindest/node:v1.35.8@sha256:07b2536e30b803ed61d1677a79df6115f798ce64c80f9e22f6ed45afd09323c0"
)
KWOK_IMAGES = {
    "kube-apiserver": "registry.k8s.io/kube-apiserver:v1.35.12@sha256:7e0d6a98b496500629592528f2a2d575863abb9c3f99a16f511c69fa7f504d74",
    "kube-controller-manager": "registry.k8s.io/kube-controller-manager:v1.35.12@sha256:61e9795524744609e7e7b40288f5fc39fcf81f5a1ffad8bcb29af5a68303a96b",
    "kube-scheduler": "registry.k8s.io/kube-scheduler:v1.35.12@sha256:052fa80b92f4c89a969b400fdc0c2f87f307c9310b7ee3abbcebf5a41c2e62a7",
    "etcd": "registry.k8s.io/etcd:3.6.18-0@sha256:476376559da943bafe3b507f7066837a7d8e056bac011e81ccea36b1629055e3",
    "kwok-controller": "registry.k8s.io/kwok/kwok:v0.8.0@sha256:6d25aa8fbdfe78845423160bf125b5513f9522e2770981f0945c2a250c2b26f0",
}
# The fake worker fixture (ticket 29): its manifests, its workers' label, and the
# actions that need real pods.
FAKE_WORKER = ROOT / "fixtures/fake_worker/deploy"
WORKERS = "app.kubernetes.io/name=fake-worker"
KIND_ONLY = {
    "deploy",
    "smoke",
    "image-load",
    "fake-worker-deploy",
    "fake-worker-smoke",
    "keda-e2e",
    "observability-up",
    "observability-down",
    "observability-smoke",
    "grafana",
}
# What the smoke sets on four workers through control, and what each one's status
# endpoint must then answer, byte for byte (worker_contract.allium). Every body
# names every member, so a second run resets what the first set.
MIXED = [
    ("idle", (0, True, "none"), (200, '{"cost":0,"accepting":true}')),
    ("busy", (1800, True, "none"), (200, '{"cost":1800,"accepting":true}')),
    ("draining", (500, False, "none"), (200, '{"cost":500,"accepting":false}')),
    ("absent", (0, True, "not_found"), (404, "not found\n")),
]
# How long the smoke repeats a request before it takes the answer as final.
ANSWER_SECONDS = 15
# How long the smoke waits for four Ready workers: a run straight after another
# starts while the replacements for the pods that run deleted still start.
WORKER_SECONDS = 120
# Loopback only: a proxy in the environment never sees the smoke's requests.
LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# knarr's install on the worktree cluster: the chart as release knarr in the
# kubeconfig's namespace (helm-chart ticket 03). Each variant adds to it:
# e2e-fast a values file, wrong-ca a test-only patch on the render.
NAMESPACE = "default"
VARIANTS = {
    "base": (),
    "e2e-fast": ("--values", str(ROOT / "fixtures/chart-values/e2e-fast.yaml")),
    "wrong-ca": (),
}
# Ticket 14's wrong-CA case: the reconciler is given a CA the apiserver does not
# chain to, from the ConfigMap knarr-wrong-ca that wrong-ca.sh creates from a
# throwaway certificate, so it sees unknown_ca and never succeeds.
WRONG_CA = ROOT / "fixtures/wrong-ca/patch.json"
# Helm 4 installs and upgrades by server-side apply as this field manager.
HELM_MANAGER = "helm"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def output(*args):
    return run(*args, capture_output=True).stdout.strip()


def eventually(command, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip():
            return
        time.sleep(0.5)
    raise RuntimeError(f"Timed out: {command}")


def ready():
    eventually(["kubectl", "get", "nodes", "-o", "name", "--request-timeout=5s"])
    run("kubectl", "wait", "--for=condition=Ready", "node", "--all", "--timeout=180s")
    eventually(
        ["kubectl", "get", "serviceaccount", "default", "-o", "name", "--request-timeout=5s"]
    )


def smoke(state):
    with port_forward(state, "deployment/knarr", 8080) as port:
        for endpoint in ["healthz", "readyz", "metrics"]:
            body = output(
                "curl",
                "--noproxy",
                "*",
                "--fail",
                "--silent",
                "--show-error",
                "--max-time",
                "5",
                f"http://127.0.0.1:{port}/{endpoint}",
            )
            if endpoint == "metrics":
                if not re.search(r"^knarr_startups_total 1(?:\.0)?$", body, re.MULTILINE):
                    raise RuntimeError("startup counter missing or incorrect")
                if "erlang_vm_" not in body:
                    raise RuntimeError("VM collectors missing")
            elif body != "ok":
                raise RuntimeError(f"unexpected /{endpoint} response: {body!r}")
            print(f"ok /{endpoint}")


@contextlib.contextmanager
def port_forward(state, target, port, namespace=None):
    """Forward a loopback port to `port` on `target`, in `namespace` or the
    kubeconfig's, and yield it. kubectl asks the OS to allocate the port,
    avoiding a probe/bind race. Each forward logs to its own file under .cluster/."""
    log_path = state / f"port-forward-{re.sub(r'[^A-Za-z0-9.-]', '-', target)}-{port}.log"
    scope = [] if namespace is None else [f"--namespace={namespace}"]
    with log_path.open("w+") as log:
        forward = subprocess.Popen(
            ["kubectl", "port-forward", "--address=127.0.0.1", *scope, target, f":{port}"],
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 30
            local = None
            while local is None and time.monotonic() < deadline and forward.poll() is None:
                log.seek(0)
                match = re.search(rf"Forwarding from 127\.0\.0\.1:(\d+) -> {port}\b", log.read())
                if match:
                    local = int(match[1])
                else:
                    time.sleep(0.1)
            if local is None:
                raise RuntimeError(f"port-forward to {target} failed; see {log_path}")
            yield local
        finally:
            forward.terminate()
            try:
                forward.wait(timeout=5)
            except subprocess.TimeoutExpired:
                forward.kill()
                forward.wait()


def http(method, url, body=None):
    """One plain-HTTP request over loopback: its status and body, errors included.
    A transport failure is status 0 with the error, for the caller to retry."""
    data = None if body is None else body.encode()
    request = urllib.request.Request(url, data=data, method=method)  # noqa: S310 - loopback http
    try:
        with LOOPBACK.open(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()
    except (urllib.error.URLError, OSError) as error:
        return 0, str(error)


def answer(method, url, body=None, *, accept, what):
    """Repeat a request for up to ANSWER_SECONDS until `accept` takes its answer: a
    fresh port-forward can drop a connection, and a worker takes a moment to see
    its own SIGTERM."""
    deadline = time.monotonic() + ANSWER_SECONDS
    while not accept(got := http(method, url, body)) and time.monotonic() < deadline:
        time.sleep(0.2)
    if not accept(got):
        raise RuntimeError(f"{what}: got {got!r}")
    return got


def exactly(wanted):
    return lambda got: got == wanted


def expect(got, wanted, what):
    if got != wanted:
        raise RuntimeError(f"{what}: wanted {wanted!r}, got {got!r}")


def live(pod):
    """Ready and not terminating. A pod being deleted stays Running while it
    drains, so phase alone would count it."""
    return "deletionTimestamp" not in pod["metadata"] and any(
        condition.get("type") == "Ready" and condition.get("status") == "True"
        for condition in pod.get("status", {}).get("conditions", [])
    )


def ready_workers():
    """The worker pods the smoke may use: the live ones."""
    pods = json.loads(output("kubectl", "get", "pods", "-l", WORKERS, "-o", "json"))["items"]
    return sorted(pod["metadata"]["name"] for pod in pods if live(pod))


def await_workers(count):
    deadline = time.monotonic() + WORKER_SECONDS
    while len(pods := ready_workers()) < count and time.monotonic() < deadline:
        time.sleep(1)
    if len(pods) < count:
        raise RuntimeError(f"{count} ready fake workers needed, found {len(pods)}")
    return pods[:count]


def fake_worker_smoke(state):
    """Set mixed states on four workers through control and read each back from
    its status endpoint; then delete a busy and an idle worker, read the busy one
    while it drains, and find both kill records at the collector by pod name.
    It ends with the Deployment rolled out again, so a next run finds four."""
    pods = await_workers(len(MIXED))
    with port_forward(state, "service/fake-worker-collector", 8081) as collector:
        kills = f"http://127.0.0.1:{collector}/kills"
        answer("DELETE", kills, accept=exactly((204, "")), what="clearing the collector")
        for pod, (label, (cost, accepting, failure), wanted) in zip(pods, MIXED, strict=True):
            with (
                port_forward(state, f"pod/{pod}", 8081) as control,
                port_forward(state, f"pod/{pod}", 8080) as status,
            ):
                body = json.dumps(
                    {"cost": cost, "accepting": accepting, "failure": failure, "latency_ms": 0}
                )
                url = f"http://127.0.0.1:{control}/control"
                answer("PUT", url, body, accept=lambda got: got[0] == 200, what=f"{pod} control")
                url = f"http://127.0.0.1:{status}/knarr/v1/status"
                got = answer("GET", url, accept=exactly(wanted), what=f"{pod} status")
                print(f"ok {label} {pod}: {got[0]} {got[1].strip()}")
        idle, busy = pods[0], pods[1]
        # StatusEndpoint.Served in the cluster: the busy worker answers while it drains.
        with port_forward(state, f"pod/{busy}", 8080) as status:
            run("kubectl", "delete", "pod", busy, "--wait=false")
            url = f"http://127.0.0.1:{status}/knarr/v1/status"
            draining = (200, '{"cost":1800,"accepting":false}')
            got = answer("GET", url, accept=exactly(draining), what=f"{busy} draining")
            print(f"ok draining after SIGTERM {busy}: {got[1]}")
        run("kubectl", "delete", "pod", idle, "--wait=true", "--timeout=60s")
        run("kubectl", "wait", "--for=delete", f"pod/{busy}", "--timeout=60s")
        status_code, listed = http("GET", kills)
        expect(status_code, 200, "listing kills")
        records = {record["pod"]: record for record in json.loads(listed)["kills"]}
        for pod, busy_flag, cost in [(busy, True, 1800), (idle, False, 0)]:
            wanted = {"pod": pod, "busy": busy_flag, "cost": cost, "accepting": True}
            expect(records.get(pod), wanted, f"{pod} kill record")
            print(f"ok kill record {pod}: busy={str(busy_flag).lower()}")
    run("kubectl", "rollout", "status", "deployment/fake-worker", "--timeout=120s")


def render_fake_worker(state, image):
    """Write the fake worker's manifests, pointed at the local image and marked with
    its ID so a rebuilt image rolls out, to .cluster/render/fake-worker/."""
    target = state / "render" / "fake-worker"
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    data = json.loads((FAKE_WORKER / "resources.json").read_text())
    image_id = output("docker", "image", "inspect", "--format={{.Id}}", image)
    for item in data["items"]:
        if item["kind"] == "Deployment":
            template = item["spec"]["template"]
            template["spec"]["containers"][0]["image"] = image
            template["metadata"].setdefault("annotations", {})["knarr.dev/local-image-id"] = (
                image_id
            )
    (target / "resources.json").write_text(json.dumps(data))
    shutil.copyfile(FAKE_WORKER / "kustomization.yaml", target / "kustomization.yaml")
    return target


def chart_values(image, image_id):
    """The chart values that point it at the local image, marked with its ID so a
    rebuilt image under the same tag rolls out."""
    repository, colon, tag = image.rpartition(":")
    if not colon or not repository or "/" in tag:
        raise ValueError(f"the image must be repository:tag, not {image}")
    # --set-string: --set would read a tag such as 20261017, true or null as a
    # number, a boolean or null, which the schema refuses or the chart drops.
    return (
        "--set-string",
        f"image.repository={repository}",
        "--set-string",
        f"image.tag={tag}",
        "--set-string",
        f"podAnnotations.knarr\\.dev/local-image-id={image_id}",
    )


def wrong_ca(values):
    """The chart's render with fixtures/wrong-ca's patch, every resource marked as
    the release's, as Helm marks what it installs."""
    return chart.canonical(
        chart.render(*values, namespace=NAMESPACE),
        patches=[WRONG_CA],
        annotations={
            "meta.helm.sh/release-name": chart.RELEASE,
            "meta.helm.sh/release-namespace": NAMESPACE,
        },
    )


def environment(action, checkout):
    """Scope this process to the worktree's cluster for `action`: the runner, the
    cluster's name and its state directory. Every command it runs afterwards
    sees only the worktree's kubeconfig, never the caller's context or an
    in-cluster service account. Shared with keda_e2e.py."""
    runner = os.environ.get("KNARR_CLUSTER", "kind")
    if runner not in {"kind", "kwok"}:
        raise ValueError("KNARR_CLUSTER must be kind or kwok")
    if runner != "kind" and action in KIND_ONLY:
        raise ValueError(f"{action} requires kind; kwok pods do not run containers")
    name = output("sh", str(ROOT / "scripts/cluster-name.sh"), str(checkout), "name")
    state = checkout / ".cluster"
    marker = state / "runner"
    if marker.exists() and marker.read_text().strip() != runner:
        raise ValueError(
            "run cluster-down with the previous KNARR_CLUSTER before changing runners"
        )
    if action not in {"up", "down"} and not (state / "kubeconfig").is_file():
        raise ValueError("local kubeconfig missing; run cluster-up first")
    os.environ.pop("KUBERNETES_SERVICE_HOST", None)
    os.environ.pop("KUBERNETES_SERVICE_PORT", None)
    os.environ["KUBECONFIG"] = str(state / "kubeconfig")
    os.environ["KWOK_WORKDIR"] = str(state / "kwok")
    os.environ["KWOK_KUBE_VERSION"] = "v1.35.5"
    return runner, name, state


def deploy(name, state, image, variant):
    """Load knarr's image into kind and install the chart, with the variant's values.

    `helm upgrade --install --wait` installs or upgrades release knarr in place.
    wrong-ca never becomes Ready by design, so it is applied without a wait:
    server-side, as Helm's own field manager, so the next install owns, and
    removes, the CA file and volume it adds.
    """
    run("kind", "load", "docker-image", image, "--name", name)
    values = chart_values(image, output("docker", "image", "inspect", "--format={{.Id}}", image))
    if variant == "wrong-ca":
        rendered = state / "render" / "wrong-ca.yaml"
        rendered.parent.mkdir(parents=True, exist_ok=True)
        rendered.write_text(wrong_ca(values))
        run(
            "kubectl",
            "apply",
            "--server-side",
            f"--field-manager={HELM_MANAGER}",
            "-f",
            str(rendered),
        )
        return
    run(
        "helm",
        "upgrade",
        "--install",
        chart.RELEASE,
        str(chart.CHART),
        "--namespace",
        NAMESPACE,
        "--server-side=true",
        "--reset-values",
        "--wait",
        "--timeout",
        "120s",
        *values,
        *VARIANTS[variant],
    )


def fake_worker_deploy(name, state, image, extra=()):
    """Load the fake worker's image into kind and roll out its manifests, and
    any `extra` manifest files after them."""
    run("kind", "load", "docker-image", image, "--name", name)
    rendered = output("kustomize", "build", str(render_fake_worker(state, image)))
    run("kubectl", "apply", "-f", "-", input=rendered)
    for path in extra:
        run("kubectl", "apply", "-f", str(path))
    # Workers reach the collector by its Service name, so DNS must answer.
    run(
        "kubectl",
        "rollout",
        "status",
        "--namespace=kube-system",
        "deployment/coredns",
        "--timeout=120s",
    )
    for deployment in ("fake-worker-collector", "fake-worker"):
        run("kubectl", "rollout", "status", f"deployment/{deployment}", "--timeout=120s")


def main():
    action, checkout = sys.argv[1:3]
    checkout = Path(checkout).resolve()
    runner, name, state = environment(action, checkout)
    marker = state / "runner"
    default = "fake-worker" if action.startswith("fake-worker") else "knarr"
    image = sys.argv[3] if len(sys.argv) > 3 else f"{default}:{name}"
    variant = sys.argv[4] if len(sys.argv) > 4 else "base"
    if variant not in VARIANTS:
        raise ValueError(f"unknown deployment variant: {variant}")
    if action == "down":
        run(
            "kind" if runner == "kind" else "kwokctl",
            "delete",
            "cluster",
            "--name",
            name,
            "--kubeconfig",
            os.environ["KUBECONFIG"],
        )
        if state.exists():
            shutil.rmtree(state)
    elif action == "up":
        state.mkdir(exist_ok=True, mode=0o700)
        marker.write_text(runner)
        if runner == "kind":
            existing = output("kind", "get", "clusters").splitlines()
            if name not in existing:
                run(
                    "kind",
                    "create",
                    "cluster",
                    "--name",
                    name,
                    "--image",
                    KIND_NODE,
                    "--kubeconfig",
                    os.environ["KUBECONFIG"],
                    "--wait",
                    "180s",
                )
            else:
                run(
                    "kind",
                    "export",
                    "kubeconfig",
                    "--name",
                    name,
                    "--kubeconfig",
                    os.environ["KUBECONFIG"],
                )
        else:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = str(sock.getsockname()[1])
            images = [
                argument
                for key, value in KWOK_IMAGES.items()
                for argument in (f"--{key}-image", value)
            ]
            run(
                "kwokctl",
                "create",
                "cluster",
                "--name",
                name,
                "--runtime",
                "docker",
                "--kubeconfig",
                os.environ["KUBECONFIG"],
                "--kube-apiserver-port",
                port,
                "--wait",
                "180s",
                *images,
            )
            run("kwokctl", "scale", "node", "--name", name, "--replicas", "1")
        ready()
    elif action == "ready":
        ready()
    elif action == "image-load":
        run("kind", "load", "docker-image", image, "--name", name)
    elif action == "deploy":
        deploy(name, state, image, variant)
    elif action == "smoke":
        smoke(state)
    elif action == "fake-worker-deploy":
        fake_worker_deploy(name, state, image)
    elif action == "fake-worker-smoke":
        fake_worker_smoke(state)
    elif action == "diagnostics":
        for args in [
            ("get", "pods", "-o", "wide"),
            ("describe", "deployment/knarr"),
            ("describe", "pods", "-l", "app.kubernetes.io/name=knarr"),
            ("logs", "deployment/knarr", "--all-containers", "--tail=100"),
            ("logs", "deployment/knarr", "--all-containers", "--previous", "--tail=100"),
            ("describe", "pods", "-l", "app.kubernetes.io/part-of=knarr-fixtures"),
            ("logs", "-l", "app.kubernetes.io/part-of=knarr-fixtures", "--tail=100"),
            ("get", "events", "--sort-by=.lastTimestamp"),
        ]:
            subprocess.run(["kubectl", *args], check=False)
    else:
        raise ValueError(f"unknown cluster action: {action}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        # chart.render() captures helm's output; without this its message is lost.
        sys.stderr.write(getattr(error, "stderr", None) or "")
        print(f"cluster: {error}", file=sys.stderr)
        sys.exit(1)
