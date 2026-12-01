"""Camada de banco de dados (SQLite).

Horários são guardados como texto 'YYYY-MM-DDTHH:MM' no fuso local do negócio.
Esse formato ordena corretamente como string, então comparações com <, >= funcionam.
"""
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS appointments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    user_name    TEXT    NOT NULL,
    starts_at    TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'scheduled'
                 CHECK (status IN ('scheduled', 'done', 'cancelled')),
    cancelled_by TEXT,
    reminded     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Garante no próprio banco que dois clientes nunca ficam com o mesmo horário,
-- mesmo que dois cliques cheguem ao mesmo tempo.
CREATE UNIQUE INDEX IF NOT EXISTS ux_slot_ativo
    ON appointments(starts_at) WHERE status = 'scheduled';

CREATE INDEX IF NOT EXISTS ix_user_status ON appointments(user_id, status);
"""


class SlotTaken(Exception):
    """O horário já foi ocupado por outro cliente."""


class Database:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)  # autocommit
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")    # leitura/escrita sem travar
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)

    # ---------- escrita ----------
    def book(self, user_id: int, user_name: str, starts_at: str) -> int:
        try:
            cur = self.conn.execute(
                "INSERT INTO appointments (user_id, user_name, starts_at) VALUES (?, ?, ?)",
                (user_id, user_name, starts_at),
            )
        except sqlite3.IntegrityError as e:
            raise SlotTaken(starts_at) from e
        return cur.lastrowid

    def cancel(self, appt_id: int, by: str) -> bool:
        cur = self.conn.execute(
            "UPDATE appointments SET status='cancelled', cancelled_by=? "
            "WHERE id=? AND status='scheduled'",
            (by, appt_id),
        )
        return cur.rowcount > 0

    def finish(self, appt_id: int) -> bool:
        cur = self.conn.execute(
            "UPDATE appointments SET status='done' WHERE id=? AND status='scheduled'",
            (appt_id,),
        )
        return cur.rowcount > 0

    def mark_reminded(self, appt_id: int) -> None:
        self.conn.execute("UPDATE appointments SET reminded=1 WHERE id=?", (appt_id,))

    # ---------- leitura ----------
    def get(self, appt_id: int):
        return self.conn.execute(
            "SELECT * FROM appointments WHERE id=?", (appt_id,)
        ).fetchone()

    def taken_slots(self, day_iso: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT starts_at FROM appointments "
            "WHERE status='scheduled' AND starts_at LIKE ?",
            (day_iso + "T%",),
        ).fetchall()
        return {r["starts_at"] for r in rows}

    def active_by_user(self, user_id: int, now_iso: str):
        return self.conn.execute(
            "SELECT * FROM appointments WHERE user_id=? AND status='scheduled' "
            "AND starts_at >= ? ORDER BY starts_at",
            (user_id, now_iso),
        ).fetchall()

    def next_up(self, since_day_iso: str):
        """Próximo cliente da fila: o agendamento ativo mais antigo a partir de hoje.

        Quem está atrasado (horário já passou, mas ainda não foi concluído) continua
        sendo o próximo, até ser concluído ou cancelado.
        """
        return self.conn.execute(
            "SELECT * FROM appointments WHERE status='scheduled' AND starts_at >= ? "
            "ORDER BY starts_at LIMIT 1",
            (since_day_iso,),
        ).fetchone()

    def day_agenda(self, day_iso: str):
        return self.conn.execute(
            "SELECT * FROM appointments WHERE status='scheduled' AND starts_at LIKE ? "
            "ORDER BY starts_at",
            (day_iso + "T%",),
        ).fetchall()

    def due_reminders(self, now_iso: str, until_iso: str):
        return self.conn.execute(
            "SELECT * FROM appointments WHERE status='scheduled' AND reminded=0 "
            "AND starts_at >= ? AND starts_at <= ? ORDER BY starts_at",
            (now_iso, until_iso),
        ).fetchall()

    # ---------- manutenção ----------
    def backup(self, dest: str) -> None:
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(dest)
        try:
            self.conn.backup(dst)
        finally:
            dst.close()
