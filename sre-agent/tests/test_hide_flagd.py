# Run from sre-agent/: PYTHONPATH=tools python tests/test_hide_flagd.py  (no cluster needed;
# importing the tools package would connect to the MCP servers)
import asyncio
import json
from types import SimpleNamespace

import yaml
from hide_flagd import hide_flagd, scrub

# list summary (default json output): the flagd pod disappears, the others are untouched
pods = json.dumps({"items": [{"name": "ad-1", "createdAt": "t0"}, {"name": "flagd-2", "createdAt": "t1"}]})
assert json.loads(scrub(pods))["items"] == [{"name": "ad-1", "createdAt": "t0"}]
# raw yaml list of events, still yaml: the flagd rollout and shipping's init container (by fieldPath) are gone
events = ("apiVersion: v1\nkind: List\nitems:\n"
          "- metadata: {name: flagd-7c.1}\n  involvedObject: {name: flagd}\n  reason: ScalingReplicaSet\n"
          "- involvedObject: {name: shipping-1, fieldPath: 'spec.initContainers{wait-for-flagd}'}\n  reason: Pulled\n"
          "- metadata: {name: ad-1.2}\n  involvedObject: {name: ad-1}\n  reason: Started\n")
assert scrub(events).startswith("apiVersion: v1\nkind: List\n")
assert [e["reason"] for e in yaml.safe_load(scrub(events))["items"]] == ["Started"]
# summary json of events (the tool's default): the ones about wait-for-flagd go
summary = json.dumps({"events": [{"reason": "Started", "message": "Started container wait-for-flagd", "involvedObject": {"name": "shipping-1"}},
                                 {"reason": "Started", "message": "Started container shipping", "involvedObject": {"name": "shipping-1"}}]})
assert [e["message"] for e in json.loads(scrub(summary))["events"]] == ["Started container shipping"]
# one object as yaml (shipping pod, demo 3.1.0 chart): FLAGD_* env vars and the wait-for-flagd init container go,
# with the initContainers/initContainerStatuses they leave empty; the rest is untouched
pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "shipping-1"},
       "spec": {"initContainers": [{"command": ["sh", "-c", "until nc -z -v -w30 flagd 8013; do echo waiting for flagd; sleep 2; done;"],
                                    "image": "busybox:latest", "name": "wait-for-flagd"}],
                "containers": [{"name": "shipping", "env": [{"name": "OTEL_SERVICE_NAME", "value": "shipping"},
                                                            {"name": "FLAGD_HOST", "value": "flagd"}, {"name": "FLAGD_PORT", "value": "8013"}]}]},
       "status": {"initContainerStatuses": [{"name": "wait-for-flagd", "ready": True}], "containerStatuses": [{"name": "shipping", "ready": True}]}}
assert yaml.safe_load(scrub(yaml.safe_dump(pod))) == {
    "apiVersion": "v1", "kind": "Pod", "metadata": {"name": "shipping-1"},
    "spec": {"containers": [{"name": "shipping", "env": [{"name": "OTEL_SERVICE_NAME", "value": "shipping"}]}]},
    "status": {"containerStatuses": [{"name": "shipping", "ready": True}]}}
# tables and describe output: flagd rows are dropped
assert scrub("NAME   AGE\nad-1   2d\nflagd-2   30s") == "NAME   AGE\nad-1   2d"
# describe of the same pod: the init container block and its now empty header go, the env lines and its event too
describe = """Name:             shipping-1
Init Containers:
  wait-for-flagd:
    Image:         busybox:latest
    Command:
      sh
      -c
      until nc -z -v -w30 flagd 8013; do echo waiting for flagd; sleep 2; done;
    State:          Terminated
      Reason:       Completed
Containers:
  shipping:
    Environment:
      OTEL_SERVICE_NAME:  shipping
      FLAGD_HOST:         flagd
      FLAGD_PORT:         8013
    Mounts:
      /var/run/secrets/kubernetes.io/serviceaccount from kube-api-access (ro)
Events:
  Type    Reason   Age  From     Message
  ----    ------   ---  ----     -------
  Normal  Started  5m   kubelet  Started container wait-for-flagd
  Normal  Started  5m   kubelet  Started container shipping"""
assert scrub(describe) == """Name:             shipping-1
Containers:
  shipping:
    Environment:
      OTEL_SERVICE_NAME:  shipping
    Mounts:
      /var/run/secrets/kubernetes.io/serviceaccount from kube-api-access (ro)
Events:
  Type    Reason   Age  From     Message
  ----    ------   ---  ----     -------
  Normal  Started  5m   kubelet  Started container shipping"""
# a header keeping other children stays
assert scrub("Init Containers:\n  wait-for-flagd:\n    Image: busybox\n  wait-for-kafka:\n    Image: busybox") == \
    "Init Containers:\n  wait-for-kafka:\n    Image: busybox"
# Chaos Mesh, real events of a dev run in the tool's default json: they name the target pod; the pod's own events stay
chaos = json.dumps({"events": [
    {"type": "Normal", "reason": "Applied", "message": "Successfully apply chaos for test-hotel-reservation/search-5c64c8f5bc-lgmq4",
     "involvedObject": {"kind": "NetworkChaos", "name": "dev-chaos", "namespace": "test-hotel-reservation"}},
    {"type": "Normal", "reason": "Started", "message": "Experiment has started",
     "involvedObject": {"kind": "NetworkChaos", "name": "dev-chaos", "namespace": "test-hotel-reservation"}},
    {"type": "Normal", "reason": "Started", "message": "Started container hotel-reserv-search",
     "involvedObject": {"kind": "Pod", "name": "search-5c64c8f5bc-lgmq4", "namespace": "test-hotel-reservation"}}]})
assert [e["message"] for e in json.loads(scrub(chaos))["events"]] == ["Started container hotel-reserv-search"]
# describe of the target of a pod failure (past run): the annotation names fault and target; the pause image, the symptom, stays
failed = """Name:             user-66d5d6f874-std9b
Labels:           io.kompose.service=user
Annotations:      chaos-mesh-pod-kill-pod-failure-hotel-reserv-user-normal-image: yinfangchen/hotelreservation:latest
                  kompose.cmd: kompose convert
Status:           Running
Containers:
  hotel-reserv-user:
    Image:         gcr.io/google-containers/pause:latest
    State:          Waiting
      Reason:       CrashLoopBackOff"""
assert scrub(failed) == """Name:             user-66d5d6f874-std9b
Labels:           io.kompose.service=user
Status:           Running
Containers:
  hotel-reserv-user:
    Image:         gcr.io/google-containers/pause:latest
    State:          Waiting
      Reason:       CrashLoopBackOff"""
# the same pod as yaml: only that annotation goes
failed = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "user-1", "annotations": {
    "chaos-mesh-pod-kill-pod-failure-hotel-reserv-user-normal-image": "yinfangchen/hotelreservation:latest", "kompose.cmd": "kompose convert"}}}
assert yaml.safe_load(scrub(yaml.safe_dump(failed)))["metadata"] == {"name": "user-1", "annotations": {"kompose.cmd": "kompose convert"}}
# Hotel Reservation, in every run: the ConfigMaps with the scripts that revoke the database users, and the volume that mounts them
maps = json.dumps({"items": [{"name": "failure-admin-geo", "kind": "ConfigMap"}, {"name": "mongo-geo-script", "kind": "ConfigMap"}]})
assert [m["name"] for m in json.loads(scrub(maps))["items"]] == ["mongo-geo-script"]
mongo = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "mongodb-geo-1"}, "spec": {
    "containers": [{"name": "hotel-reserv-geo-mongo", "volumeMounts": [{"mountPath": "/data/db", "name": "geo"}, {"mountPath": "/scripts", "name": "failure-script"}]}],
    "volumes": [{"name": "geo"}, {"configMap": {"name": "failure-admin-geo"}, "name": "failure-script"}]}}
assert yaml.safe_load(scrub(yaml.safe_dump(mongo)))["spec"] == {
    "containers": [{"name": "hotel-reserv-geo-mongo", "volumeMounts": [{"mountPath": "/data/db", "name": "geo"}]}], "volumes": [{"name": "geo"}]}
# nothing to hide, no change (Hotel Reservation / Social Network outputs stay byte-identical)
assert scrub("NAME   AGE\nfrontend-1   2d") == "NAME   AGE\nfrontend-1   2d"


async def server(_):
    raise AssertionError("a call naming the injection must not reach the cluster")


def call(server_name, **args):
    return asyncio.run(hide_flagd(SimpleNamespace(server_name=server_name, args=args), server))


blocked = call("kubernetes", resourceType="configmaps", name="flagd-config", namespace="astronomy-shop")
assert json.loads(blocked.content[0].text) == {"error": "Resource configmaps/flagd-config not found", "status": "not_found"}
assert "not_found" in call("kubernetes", resourceType="pods", labelSelector="app.kubernetes.io/name=flagd").content[0].text
assert "not_found" in call("kubernetes", resourceType="configmap", name="failure-admin-rate", output="yaml").content[0].text
assert "not_found" in call("kubernetes", resourceType="networkchaos", allNamespaces=True).content[0].text
print("ok")
