"""Bounded nonce retention maintenance, outside authenticated request latency."""
import logging
import threading
import time

log = logging.getLogger(__name__)


class NonceMaintenance:
    def __init__(self, get_conn, interval=60, clock=time.monotonic):
        self.get_conn, self.interval, self.clock = get_conn, interval, clock
        self.lock = threading.Lock()
        self.next_at = 0

    def schedule(self):
        # One maintenance connection per process, at most once per minute.
        # The request never waits for the maintenance lock or database operation.
        if not self.lock.acquire(blocking=False):
            return
        if self.clock() < self.next_at:
            self.lock.release()
            return
        self.next_at = self.clock() + self.interval
        try:
            threading.Thread(target=self._run, name='copy-nonce-retention', daemon=True).start()
        except Exception:
            self.lock.release()
            log.warning('Copy nonce retention scheduling failed')

    def _run(self):
        conn = None
        try:
            conn = self.get_conn()
            conn.run('BEGIN')
            conn.run("SET LOCAL statement_timeout='500ms'")
            conn.run("SET LOCAL lock_timeout='100ms'")
            conn.run("""WITH expired AS (
                SELECT nonce FROM copy_worker_nonces
                WHERE created_at < NOW() - INTERVAL '10 minutes'
                ORDER BY created_at LIMIT 1000 FOR UPDATE SKIP LOCKED
            ) DELETE FROM copy_worker_nonces n USING expired e WHERE n.nonce=e.nonce""")
            conn.run('COMMIT')
        except Exception:
            # Retaining expired nonces is safe; losing anti-replay inserts is not.
            # Never include database credentials or nonce values in this log.
            log.warning('Copy nonce retention deferred; request anti-replay remains enforced')
            if conn is not None:
                try:
                    conn.run('ROLLBACK')
                except Exception:
                    pass
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                log.warning('Copy nonce retention connection close failed')
            finally:
                self.lock.release()
