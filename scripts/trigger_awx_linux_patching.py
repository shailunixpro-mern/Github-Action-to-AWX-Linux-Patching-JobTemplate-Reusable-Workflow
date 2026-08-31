#!/usr/bin/env python3

import argparse
import json
import os
import sys
import time
from typing import Any, Dict

import requests


TERMINAL_STATES = {"successful", "failed", "error", "canceled"}
MAX_OUTPUT_LOG_CHARS = 60000


def get_required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Required environment variable '{name}' is empty or missing")
    return value


def as_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def build_session(awx_username: str, awx_password: str, verify_ssl: bool) -> requests.Session:
    session = requests.Session()
    session.auth = (awx_username, awx_password)
    session.verify = verify_ssl

    if not verify_ssl:
        requests.packages.urllib3.disable_warnings()  # type: ignore[attr-defined]

    return session


def get_single_result_id(
    session: requests.Session,
    awx_url: str,
    endpoint: str,
    object_name: str,
    object_label: str,
) -> int:
    url = f"{awx_url}/api/v2/{endpoint}/"
    response = session.get(url, params={"name": object_name, "page_size": 200}, timeout=30)
    response.raise_for_status()

    results = response.json().get("results", [])
    if not results:
        raise RuntimeError(f"{object_label} '{object_name}' not found in AWX")

    exact_matches = [item for item in results if item.get("name") == object_name]
    if len(exact_matches) > 1:
        raise RuntimeError(f"Multiple {object_label} entries found with exact name '{object_name}'")

    chosen = exact_matches[0] if exact_matches else results[0]
    return int(chosen["id"])


def launch_awx_job(
    session: requests.Session,
    awx_url: str,
    job_template_id: int,
    inventory_id: int,
) -> int:
    launch_url = f"{awx_url}/api/v2/job_templates/{job_template_id}/launch/"
    payload = {"inventory": inventory_id}

    response = session.post(launch_url, json=payload, timeout=30)
    response.raise_for_status()

    data = response.json()
    job_id = data.get("job")
    if not job_id:
        raise RuntimeError("AWX did not return a job id after launch")

    return int(job_id)


def wait_for_job_completion(session: requests.Session, awx_url: str, job_id: int) -> Dict[str, Any]:
    job_url = f"{awx_url}/api/v2/jobs/{job_id}/"

    while True:
        response = session.get(job_url, timeout=30)
        response.raise_for_status()
        job_data = response.json()

        status = job_data.get("status", "unknown")
        print(f"Current AWX job status: {status}")

        if status in TERMINAL_STATES:
            return job_data

        time.sleep(10)


def get_job_stdout(session: requests.Session, awx_url: str, job_id: int) -> str:
    stdout_url = f"{awx_url}/api/v2/jobs/{job_id}/stdout/?format=txt_download"
    response = session.get(stdout_url, timeout=60)
    response.raise_for_status()
    return response.text


def get_log_excerpt(log_text: str, max_chars: int) -> Dict[str, Any]:
    if len(log_text) <= max_chars:
        return {
            "excerpt": log_text,
            "truncated": False,
        }

    return {
        "excerpt": log_text[:max_chars],
        "truncated": True,
    }


def write_json(path: str, payload: Dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as file_handle:
        json.dump(payload, file_handle, indent=2)


def main() -> int:
    parser = argparse.ArgumentParser(description="Trigger AWX Linux patching job template")
    parser.add_argument(
        "--output-json",
        default="awx_job_result.json",
        help="Path to write AWX execution result json",
    )
    args = parser.parse_args()

    try:
        awx_url = get_required_env("AWX_URL").rstrip("/")
        awx_username = get_required_env("AWX_USERNAME")
        awx_password = get_required_env("AWX_PASSWORD")
        inventory_name = get_required_env("INVENTORY_NAME")
        runner_name = get_required_env("RUNNER_NAME")
        job_template_name = get_required_env("JOB_TEMPLATE_NAME")
        verify_ssl = as_bool(os.getenv("AWX_VERIFY_SSL", "false"))

        session = build_session(awx_username, awx_password, verify_ssl)

        print(f"Looking up Job Template: {job_template_name}")
        job_template_id = get_single_result_id(
            session,
            awx_url,
            "job_templates",
            job_template_name,
            "Job Template",
        )

        print(f"Looking up Inventory: {inventory_name}")
        inventory_id = get_single_result_id(
            session,
            awx_url,
            "inventories",
            inventory_name,
            "Inventory",
        )

        print(f"Launching job template id {job_template_id} with inventory id {inventory_id}")
        job_id = launch_awx_job(session, awx_url, job_template_id, inventory_id)

        print(f"Launched AWX Job ID: {job_id}")
        job_data = wait_for_job_completion(session, awx_url, job_id)
        job_stdout = get_job_stdout(session, awx_url, job_id)

        final_status = str(job_data.get("status", "unknown"))
        awx_job_api_url = f"{awx_url}/api/v2/jobs/{job_id}/"
        awx_job_log_file = f"awx_job_{job_id}_stdout.log"

        with open(awx_job_log_file, "w", encoding="utf-8") as log_file:
            log_file.write(job_stdout)

        stdout_excerpt = get_log_excerpt(job_stdout, MAX_OUTPUT_LOG_CHARS)

        result_payload = {
            "job_id": job_id,
            "job_status": final_status,
            "job_template_name": job_template_name,
            "inventory_name": inventory_name,
            "runner_name": runner_name,
            "awx_job_api_url": awx_job_api_url,
            "awx_job_log_file": awx_job_log_file,
            "awx_job_stdout_excerpt": stdout_excerpt["excerpt"],
            "awx_job_stdout_truncated": stdout_excerpt["truncated"],
        }
        write_json(args.output_json, result_payload)

        print("AWX job completed.")
        print(json.dumps(result_payload, indent=2))

        if final_status != "successful":
            print(f"AWX job ended with status: {final_status}")
            return 1

        return 0

    except Exception as exc:
        error_payload = {
            "job_id": "",
            "job_status": "error",
            "job_template_name": os.getenv("JOB_TEMPLATE_NAME", ""),
            "inventory_name": os.getenv("INVENTORY_NAME", ""),
            "runner_name": os.getenv("RUNNER_NAME", ""),
            "awx_job_api_url": "",
            "error": str(exc),
        }
        write_json(args.output_json, error_payload)
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
