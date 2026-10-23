"""Submit a model file to the NEOS Server (https://neos-server.org) and fetch the results.

usage: python neos.py COMMAND ...

    solvers [--category milp]     solvers of a category and their input formats
    submit MODEL [options]        build the job and show it (a dry run); --send submits it
    status JOB                    Done, Running, Waiting, ...
    wait JOB [--every 30]         poll until the job is done
    results JOB [--out DIR]       download the results of a finished job: results.txt and,
                                  if the solution was requested, the files in solver-output.zip
    kill JOB                      cancel a job

MODEL is an LP or MPS file, e.g. the `model.lp` that `remnant_rounds.py --export DIR` writes.
JOB is a job number from the jobs folder (`--jobs`, default ./neos_jobs, where `submit --send`
keeps the job number and password), a path to such a record, or NUMBER:PASSWORD.

The job is the solver's own template (`getSolverTemplate`) with the model, the email and the
options filled in. NEOS offers Gurobi only through its web form, so the default solver is CPLEX;
HiGHS, SCIP and COPT work too. If a `.env` file (here or in a parent folder) has NEOS_USER and
NEOS_PASSWORD, or `user` and `pw`, the job is submitted as that user; `--anonymous` does not.
Credentials are never printed.

    python neos.py submit export/model.lp --options cplex.opt           # dry run
    python neos.py submit export/model.lp --options cplex.opt --send
    python neos.py wait 12345 && python neos.py results 12345 --out export
"""

import argparse
import json
import os
import re
import sys
import time
import xmlrpc.client
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

SERVER = "https://neos-server.org:3333"
EMAIL = "haris.ballis@transopt.io"
CDATA = re.compile(r"<(\w+)><!\[CDATA\[.*?\]\]></\1>", re.DOTALL)
SIZE_WARNING = 16e6  # bytes; reported (not verified) as the size NEOS accepts
FILES = ("results.txt", "ampl.sol", "solver-output.zip", "job.in", "job.out", "job.results")
MESSAGES = (b"Output file does not exist", b"Illegal file requested")  # instead of a file


# --- credentials ----------------------------------------------------------------------------------


def find_env() -> Path | None:
    """The nearest `.env` above the current folder or this script."""
    for start in (Path.cwd(), Path(__file__).resolve().parent):
        for folder in (start, *start.parents):
            if (folder / ".env").is_file():
                return folder / ".env"
    return None


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip().removeprefix("export ").strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip("\"'")
    return values


def credentials(env_file: Path | None) -> tuple[str, str] | None:
    """(user, password) of NEOS from the environment or the `.env` file, if there are any."""
    env = read_env(env_file) if env_file else {}
    user = os.environ.get("NEOS_USER") or env.get("NEOS_USER") or env.get("user")
    password = os.environ.get("NEOS_PASSWORD") or env.get("NEOS_PASSWORD") or env.get("pw")
    return (user, password) if user and password else None


# --- the job --------------------------------------------------------------------------------------


def fill(template: str, email: str, values: dict[str, str]) -> str:
    """The template with the email and each `<tag><![CDATA[...]]></tag>` set to `values[tag]`
    (empty if there is none)."""
    tags = {m.group(1) for m in CDATA.finditer(template)}
    unknown = set(values) - tags
    if unknown:
        raise SystemExit(f"The template has no field {sorted(unknown)}; it has {sorted(tags)}")
    for tag, value in values.items():
        if "]]>" in value:
            raise SystemExit(f"The value of {tag} contains ]]>, which CDATA cannot hold")
    xml = re.sub(r"<email>.*?</email>", lambda _: f"<email>{escape(email)}</email>", template)
    return CDATA.sub(lambda m: f"<{m[1]}><![CDATA[{values.get(m[1], '')}]]></{m[1]}>", xml)


def build_job(server, model: Path, args) -> tuple[str, str, dict[str, str]]:
    """(job xml, input format, the fields filled in) for a model file."""
    input_method = args.input or {".lp": "LP", ".mps": "MPS"}.get(model.suffix.lower())
    if input_method is None:
        raise SystemExit(f"Cannot tell the format of {model.name}: use --input LP or MPS")
    template = server.getSolverTemplate(args.category, args.solver, input_method)
    tags = {m.group(1) for m in CDATA.finditer(template)}

    values = {input_method: model.read_text()}
    if args.options:
        field = next((t for t in ("options", "param") if t in tags), None)
        if field is None:
            raise SystemExit(f"{args.solver} takes no options file (fields: {sorted(tags)})")
        values[field] = args.options.read_text()
    if args.want_solution:
        values["wantsol"] = "yes"
    if args.comments:
        values["comments"] = args.comments
    for item in args.set or []:
        tag, _, value = item.partition("=")
        values[tag] = Path(value[1:]).read_text() if value.startswith("@") else value
    return fill(template, args.email, values), input_method, values


# --- jobs -----------------------------------------------------------------------------------------


def save_job(jobs: Path, record: dict) -> Path:
    jobs.mkdir(parents=True, exist_ok=True)
    path = jobs / f"{record['number']}.json"
    path.write_text(json.dumps(record, indent=2))
    path.chmod(0o600)  # holds the job password
    return path


def load_job(ref: str, jobs: Path) -> tuple[int, str]:
    if re.fullmatch(r"\d+:\S+", ref):
        number, _, password = ref.partition(":")
        return int(number), password
    path = Path(ref) if Path(ref).is_file() else jobs / f"{ref}.json"
    if not path.is_file():
        raise SystemExit(f"No job record {path}; give NUMBER:PASSWORD")
    record = json.loads(path.read_text())
    return int(record["number"]), record["password"]


def decode(result) -> bytes:
    """The bytes of a base-64 object that NEOS returns ('' while the job is running)."""
    return result.data if hasattr(result, "data") else b""


# --- commands -------------------------------------------------------------------------------------


def cmd_solvers(server, args) -> None:
    for line in sorted(server.listSolversInCategory(args.category)):
        print(line)


def cmd_submit(server, args) -> None:
    model = args.model
    xml, input_method, values = build_job(server, model, args)
    creds = None if args.anonymous else credentials(args.env or find_env())
    size = model.stat().st_size
    print(f"solver       {args.category}:{args.solver}:{input_method}")
    print(f"model        {model} ({size / 1e6:.1f} MB)")
    print(f"email        {args.email}")
    print(f"as user      {'yes (credentials from the environment or .env)' if creds else 'no'}")
    print(f"fields       {', '.join(f'{k} ({len(v):,} chars)' for k, v in values.items())}")
    print(f"job xml      {len(xml) / 1e6:.1f} MB")
    if size > SIZE_WARNING:
        print(f"warning      above {SIZE_WARNING / 1e6:.0f} MB, which NEOS is said to refuse")
    if args.xml_out:
        args.xml_out.write_text(xml)
        print(f"wrote        {args.xml_out}")
    if not args.send:
        print("dry run: nothing was sent (add --send to submit)")
        return

    number, password = (
        server.authenticatedSubmitJob(xml, *creds) if creds else server.submitJob(xml)
    )
    if number == 0:
        raise SystemExit(f"NEOS refused the job: {password}")
    record = {
        "number": number,
        "password": password,
        "solver": f"{args.category}:{args.solver}",
        "model": str(model),
        "email": args.email,
        "submitted": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    print(f"submitted    job {number}, record {save_job(args.jobs, record)}")


def cmd_status(server, args) -> None:
    print(server.getJobStatus(*load_job(args.job, args.jobs)))


def cmd_wait(server, args) -> None:
    job = load_job(args.job, args.jobs)
    last = None
    while (status := server.getJobStatus(*job)) not in ("Done", "Unknown Job", "Bad Password"):
        if status != last:
            print(f"{time.strftime('%H:%M:%S')} {status}", flush=True)
            last = status
        time.sleep(args.every)
    print(f"{time.strftime('%H:%M:%S')} {status}")
    if status != "Done":
        sys.exit(1)


def cmd_results(server, args) -> None:
    job = load_job(args.job, args.jobs)
    args.out.mkdir(parents=True, exist_ok=True)
    names = args.file or []
    if unknown := [n for n in names if n not in FILES]:
        raise SystemExit(
            f"NEOS returns only these files by name: {', '.join(FILES)} (not {unknown})"
        )
    if not names:  # the solver's log, and the files of a requested solution
        if (status := server.getJobStatus(*job)) != "Done":
            raise SystemExit(f"No results yet (status: {status})")
        log = decode(server.getFinalResultsNonBlocking(*job))
        (args.out / "results.txt").write_bytes(log)
        print(f"{args.out / 'results.txt'} ({len(log):,} bytes)")
        names = ["solver-output.zip"]
    for name in names:
        data = decode(server.getOutputFile(*job, name))
        if not data or data.startswith(MESSAGES):  # NEOS answers a missing file with a message
            print(f"no {name} for this job")
            continue
        (args.out / name).write_bytes(data)
        print(f"{args.out / name} ({len(data):,} bytes)")
        if name.endswith(".zip"):
            with zipfile.ZipFile(args.out / name) as archive:
                archive.extractall(args.out)
                print(f"  extracted {', '.join(archive.namelist())}")


def cmd_kill(server, args) -> None:
    server.killJob(*load_job(args.job, args.jobs), "killed from neos.py")
    print("kill requested")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--jobs", type=Path, default=Path("neos_jobs"), help="job records")
    commands = parser.add_subparsers(dest="command", required=True)

    sub = commands.add_parser("solvers")
    sub.add_argument("--category", default="milp")
    sub.set_defaults(run=cmd_solvers)

    sub = commands.add_parser("submit")
    sub.add_argument("model", type=Path)
    sub.add_argument("--category", default="milp")
    sub.add_argument("--solver", default="CPLEX")
    sub.add_argument("--input", choices=["LP", "MPS"], help="default: from the file extension")
    sub.add_argument("--email", default=EMAIL)
    sub.add_argument("--options", type=Path, help="the solver's options file (options or param)")
    sub.add_argument("--want-solution", action="store_true", help="return the solution file")
    sub.add_argument("--comments")
    sub.add_argument("--set", action="append", metavar="FIELD=VALUE", help="any field; @FILE")
    sub.add_argument("--env", type=Path, help="file with the credentials (default: nearest .env)")
    sub.add_argument("--anonymous", action="store_true", help="ignore the credentials")
    sub.add_argument("--xml-out", type=Path, help="also write the job xml here")
    sub.add_argument("--send", action="store_true", help="submit the job (default: a dry run)")
    sub.set_defaults(run=cmd_submit)

    for name, run in (("status", cmd_status), ("wait", cmd_wait), ("results", cmd_results)):
        sub = commands.add_parser(name)
        sub.add_argument("job")
        if name == "wait":
            sub.add_argument("--every", type=float, default=30.0, help="seconds between polls")
        if name == "results":
            sub.add_argument("--out", type=Path, default=Path("."))
            sub.add_argument(
                "--file", action="append", help="only this file (one of NEOS' named files)"
            )
        sub.set_defaults(run=run)
    sub = commands.add_parser("kill")
    sub.add_argument("job")
    sub.set_defaults(run=cmd_kill)

    args = parser.parse_args()
    args.run(xmlrpc.client.ServerProxy(SERVER, allow_none=True), args)


if __name__ == "__main__":
    main()
