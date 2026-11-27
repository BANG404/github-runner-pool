"""GitHub REST transport. All requests target the configured repository."""

import email.utils
import json
import time
import urllib.error
import urllib.parse
import urllib.request

MANAGED_EVENTS = {"push", "workflow_dispatch", "schedule"}


class APIError(RuntimeError):
    def __init__(self, method, endpoint, status, wait=0):
        super().__init__(f"GitHub {method} {endpoint}: {status or 'connection failure'}")
        self.status = status
        self.wait = wait


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_delay(headers):
    delays = [0]
    if retry := headers.get("Retry-After"):
        try:
            delays.append(int(retry) if retry.isdecimal() else email.utils.parsedate_to_datetime(retry).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            pass
    if headers.get("X-RateLimit-Remaining") == "0":
        try:
            delays.append(int(headers.get("X-RateLimit-Reset")) - time.time() + 1)
        except (TypeError, ValueError):
            pass
    return max(delays)


class GitHub:
    def __init__(self, config, token):
        self.config = config
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect())
        self.base = f"https://api.github.com/repos/{config.repository}"

    def request(self, method, endpoint, data=None, **params):
        url = f"{self.base}/{endpoint}" if endpoint else self.base
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url, method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json", "User-Agent": "github-runner-pool",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                return json.load(response) if response.status != 204 else None
        except urllib.error.HTTPError as error:
            wait = retry_delay(error.headers)
            error.close()
            raise APIError(method, endpoint, error.code, wait) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise APIError(method, endpoint, None) from None

    def paged(self, endpoint, key, **params):
        for page in range(1, 101):
            rows = self.request("GET", endpoint, per_page=100, page=page, **params)[key]
            yield from rows
            if len(rows) < 100:
                return
        raise RuntimeError(f"GitHub page limit reached for {endpoint}")

    def verify_repository(self):
        repository = self.request("GET", "")
        if repository.get("private") is not True or repository["full_name"].lower() != self.config.repository.lower():
            raise RuntimeError("The controller requires the configured repository to be private")

    def trusted_run(self, run):
        return (
            run["event"] in MANAGED_EVENTS
            and (run.get("head_repository") or {}).get("full_name", "").lower() == self.config.repository.lower()
            and run["path"].split("@", 1)[0] in self.config.allowed_workflows
            and run.get("head_branch") in self.config.allowed_branches
        )

    def queue(self):
        jobs = {}
        for status in ("in_progress", "queued"):
            for run in self.paged("actions/runs", "workflow_runs", status=status):
                if not self.trusted_run(run):
                    continue
                endpoint = f"actions/runs/{int(run['id'])}/attempts/{int(run['run_attempt'])}/jobs"
                for job in self.paged(endpoint, "jobs"):
                    if job["status"] == "queued" and not job.get("runner_id") and not job.get("runner_name"):
                        jobs[int(job["id"])] = job
        return sorted(jobs.values(), key=lambda job: (job.get("created_at") or "", job["id"]))

    def runners(self):
        return {row["name"]: row for row in self.paged("actions/runners", "runners")}

    def register(self, name, labels):
        result = self.request("POST", "actions/runners/generate-jitconfig", {
            "name": name, "runner_group_id": self.config.runner_group_id,
            "labels": sorted(labels), "work_folder": "_work",
        })
        if result["runner"]["name"] != name:
            raise RuntimeError("GitHub returned an unexpected Runner name")
        return result["encoded_jit_config"]

    def remove_label(self, runner_id, label):
        self.delete(f"actions/runners/{int(runner_id)}/labels/{urllib.parse.quote(label, safe='')}")

    def remove_runner(self, runner_id):
        self.delete(f"actions/runners/{int(runner_id)}")

    def delete(self, endpoint):
        try:
            self.request("DELETE", endpoint)
        except APIError as error:
            if error.status != 404:
                raise
