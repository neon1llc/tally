# tally/resources.py - What a command created, changed or removed, read from the command and its output.
"""Only names and ids are kept, never values. A read leaves nothing."""
from collections.abc import Iterator
import re
import shlex

AWS = re.compile(r"^\s*(?:\w+=\$\()?\s*(?:[A-Z_][A-Z0-9_]*=\S+\s+)*(?:(?:time|nohup|sudo|timeout \S+|aws-vault exec \S+ --)\s+)*aws\s+(.*)$")
CHANGES = re.compile(r"(create|run|put|update|delete|terminate|modify|attach|detach|start|stop|reboot|add|remove|associate|disassociate|enable|disable|"
                     r"register|deregister|revoke|authorize|publish|set|send|cancel|import|restore|request|schedule|tag|untag|batch-write)(-|$)")
READS = {("logs", "start-query"), ("logs", "stop-query"), ("cloudtrail", "start-query"), ("ssm", "start-session")}
# Flags whose value is a name or an id, safe to keep
NAMES = ("--function-name", "--distribution-id", "--table-name", "--role-name", "--policy-name", "--stack-name", "--alarm-name",
         "--alarm-names", "--bucket", "--key-id", "--secret-id", "--topic-arn", "--name")
SERVER = {"terminate-instances": "ended", "stop-instances": "stopped", "start-instances": "started", "reboot-instances": "restarted"}
TERRAFORM = re.compile(r"^(?:\x1b\[[0-9;]*m)*(\S+?)(?: \(deposed object \w+\))?: (Creation|Modifications|Destruction) complete", re.M)
MADE = {"Creation": "created", "Modifications": "changed", "Destruction": "removed"}
PUSHED_TO = re.compile(r"^To (?:\S+@|https://(?:\S+@)?)?github\.com[:/](\S+?)(?:\.git)?\s*$")
REF = re.compile(r"^\s*[ +*=-]?\s*(?:\[(new branch|new tag|deleted)\]|[0-9a-f]{7,}\.{2,3}[0-9a-f]{7,})\s+(?:\S+ -> )?(\S+)")
MOST = 30
EXPORTED = re.compile(r"^\s*export\s(?:.*\s)?AWS(?:_DEFAULT)?_REGION=[\"']?([a-z]{2}(?:-[a-z]+)+-\d)\b")


def words(text) -> list:
    try:
        return shlex.split(text, comments=True)
    except ValueError:
        return text.split()


def flag(args, name) -> str:
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args) and not args[i + 1].startswith("-"):
            return args[i + 1].rstrip(")")
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return ""


def aws(segment, output, exported="") -> Iterator:
    """(thing, what was done) pairs for one `aws` command. `exported` is a region set on an earlier line."""
    if not (m := AWS.match(segment)):
        return
    args = words(re.split(r"\s(?:\||\d?>)", m[1])[0])
    if "--dry-run" in args or "--dryrun" in args:
        return
    plain, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in ("--region", "--profile", "--output", "--endpoint-url", "--query", "--color"):
            skip = True
        elif not a.startswith("-"):
            plain.append(a.rstrip(")"))
    if len(plain) < 2:
        return
    service, op, rest = plain[0], plain[1], plain[2:]
    env = re.search(r"\bAWS(?:_DEFAULT)?_REGION=([\w-]+)", segment)
    zone = re.search(r'"AvailabilityZone":\s*"([a-z]{2}(?:-[a-z]+)+-\d)[a-z]"', output)
    region = flag(args, "--region") or (env[1] if env else "") or exported or (zone[1] if zone and service == "ec2" else "")
    there = f", {region}" if region and "$" not in region else ""
    if service == "s3":
        buckets = [p.split("/")[2] for p in rest if p.startswith("s3://") and "$" not in p.split("/")[2]]
        if op in ("sync", "cp", "mv") and rest and rest[-1].startswith("s3://") and buckets:
            yield f"S3 bucket {buckets[-1]}", "updated" + (" (files removed too)" if "--delete" in args else "")
        elif op in ("rm", "mb", "rb") and buckets:
            yield f"S3 bucket {buckets[0]}", {"rm": "files removed", "mb": "created", "rb": "removed"}[op]
    elif service == "ec2" and op in ("run-instances", "request-spot-instances"):
        kind = flag(args, "--instance-type") or (re.search(r'"InstanceType":\s*"([\w.-]+)"', output) or ["", ""])[1]
        ids = re.findall(r"\bi-[0-9a-f]{8,17}\b", output)
        yield " ".join(filter(None, ["AWS server", "" if "$" in kind else kind, ids[0] if ids else ""])) + there, "started"
    elif service == "ec2" and op in SERVER:
        for i in re.findall(r"\bi-[0-9a-f]{8,17}\b", segment) or re.findall(r"\bi-[0-9a-f]{8,17}\b", output) or [""]:
            yield " ".join(filter(None, ["AWS server", i])) + there, SERVER[op]
    elif CHANGES.match(op) and (service, op) not in READS:
        name = next((v for f in NAMES if (v := flag(args, f)) and "$" not in v), "")
        if service == "cloudfront" and op == "create-invalidation":
            yield " ".join(filter(None, ["CloudFront", name])), "cache cleared"
        else:
            yield " ".join(filter(None, ["AWS", service, name])) + there, op


def github(output) -> Iterator:
    repo = ""
    for line in output.splitlines():
        if m := PUSHED_TO.match(line):
            repo = m[1]
        elif repo and (m := REF.match(line)):
            yield f"GitHub {repo} {m[2]}", "deleted" if m[1] == "deleted" else "pushed"


def touched(command, output="", failed=False) -> list:
    """What one shell command changed. A failed command counts only for what its output says was done."""
    out = [(f"Terraform {address}", MADE[what]) for address, what in TERRAFORM.findall(output)]
    if re.search(r"\bgit\b[^\n;&|]*\bpush\b", command):
        out += github(output)
    if not failed:
        region = ""
        for segment in re.split(r"\n|;|&&|\|\|", command.replace("\\\n", " ")):
            if m := EXPORTED.match(segment):
                region = m[1]
            out += aws(segment, output, region)
    return out


def summed(pairs) -> list:
    """One line per thing, with all that was done to it: a server started and then ended is one line."""
    done = {}
    for thing, what in pairs:
        # A later command names a server by id alone: join it to the line that started it
        ident = re.search(r"\bi-[0-9a-f]{8,17}\b", thing)
        thing = next((t for t in done if ident and ident[0] in t), thing)
        if not ident and thing.startswith("AWS server") and what != "started":
            # No id in either command: it ends the one server started here, if there is only one
            started = [t for t in done if t.startswith("AWS server") and "started" in done[t] and what not in done[t]]
            thing = started[0] if len(started) == 1 else thing
        done.setdefault(thing, {})[what] = None
    return [f"{thing}: {' and '.join(what)}" for thing, what in done.items()][:MOST]
