"""Durable child batches owned by a specific Bot conversation or work revision."""

import json

from trade_compass_agent.bots.store import BotError, digest, encode
from trade_compass_agent.runtime.specialists.subagents import Batch


class BotSubagentJournal:
    def __init__(self, service, claim):
        self.service = service
        self.claim = claim
        work = claim.get("work")
        if work:
            review = (claim.get("research_tracking") or {}).get("current_review") or {}
            target = ("work", work["id"], work["revision"], work["continuation_count"], review.get("scheduled_for"))
        else:
            target = ("conversation", claim["event"]["id"])
        self.scope = digest([service.owner_id, claim["bot"]["id"], target, service._checkpoint_policy(claim)])

    def _validate(self, db):
        if not self.service._valid(db, self.claim):
            raise BotError("stale_run", "父任务已停止或要求已更新，子任务结果不再写入")

    def register(self, batch_id, batch):
        with self.service.connect(write=True) as db:
            self._validate(db)
            db.execute("INSERT OR IGNORE INTO bot_subagent_batches(scope,batch_id,plan,results) VALUES(?,?,?,?)",
                       (self.scope, batch_id, batch.model_dump_json(), "{}"))
            row = db.execute("SELECT results FROM bot_subagent_batches WHERE scope=? AND batch_id=?",
                             (self.scope, batch_id)).fetchone()
            return json.loads(row["results"])

    def save(self, batch_id, index, result):
        with self.service.connect(write=True) as db:
            self._validate(db)
            row = db.execute("SELECT results FROM bot_subagent_batches WHERE scope=? AND batch_id=?",
                             (self.scope, batch_id)).fetchone()
            results = json.loads(row["results"])
            results.setdefault(str(index), result)
            db.execute("UPDATE bot_subagent_batches SET results=? WHERE scope=? AND batch_id=?",
                       (encode(results), self.scope, batch_id))

    def plans(self):
        with self.service.connect() as db:
            self._validate(db)
            return [(row["batch_id"], Batch.model_validate_json(row["plan"])) for row in db.execute(
                "SELECT batch_id,plan FROM bot_subagent_batches WHERE scope=? ORDER BY rowid", (self.scope,),
            )]
