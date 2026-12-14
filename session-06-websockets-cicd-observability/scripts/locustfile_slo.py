from __future__ import annotations

import os
import random

from locust import HttpUser, constant_throughput, task

TASK_IDS = [value for value in os.environ.get("LOAD_TASK_IDS", "").split(",") if value]
TOKEN = os.environ.get("LOAD_TOKEN", "")
RPS_PER_USER = float(os.environ.get("LOAD_RPS_PER_USER", "1"))


class TaskReader(HttpUser):
    wait_time = constant_throughput(RPS_PER_USER)

    def on_start(self) -> None:
        self.client.headers["Authorization"] = f"Bearer {TOKEN}"

    @task
    def get_task(self) -> None:
        task_id = random.choice(TASK_IDS)
        self.client.get(f"/tasks/{task_id}", name="/tasks/{task_id}")
