"""Opt-in real PostgreSQL checks that also run on a clean checkout without captures."""
import os
import unittest
import uuid
from llmregression.postgres import configured_store,DatabaseError,migrations


@unittest.skipUnless(os.getenv('LLMREGRESSION_DATABASE_PROTOCOL_TESTS')=='1','Opt-in real database protocol checks')
class DatabaseProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from llmregression.qa import require_isolated_database
        require_isolated_database()

    @unittest.skipUnless(os.getenv('LLMREGRESSION_ISOLATED_TESTS')=='1','Administrative reset rollback only in an isolated database')
    def test_admin_reset_is_transactional_and_preserves_schema_and_triggers(self):
        from scripts.reset_evaluation_data import TABLES,counts,triggers
        from psycopg import sql
        store=configured_store();store.initialize()
        with store.connection() as connection:
            before=counts(connection)
            migrations_before=connection.execute('SELECT version,sha256 FROM llmregression.schema_migrations ORDER BY version').fetchall()
            triggers_before=triggers(connection)
        with self.assertRaisesRegex(ValueError,'Explicit rollback'):
            with store.connection() as connection:
                tables=sql.SQL(',').join(sql.SQL('ONLY {}').format(sql.Identifier('llmregression',name)) for name in TABLES)
                connection.execute(sql.SQL('TRUNCATE TABLE {} RESTRICT').format(tables))
                self.assertTrue(all(value==0 for value in counts(connection).values()))
                self.assertEqual(triggers(connection),triggers_before)
                raise ValueError('Explicit rollback of the actual administrative reset')
        with store.connection() as connection:
            self.assertEqual(counts(connection),before)
            self.assertEqual(triggers(connection),triggers_before)
            self.assertEqual(connection.execute('SELECT version,sha256 FROM llmregression.schema_migrations ORDER BY version').fetchall(),migrations_before)

    def test_stale_worker_cannot_finish_a_new_claim(self):
        store=configured_store()
        store.initialize()
        run_id='fenced_claim_'+uuid.uuid4().hex
        request=dict(provider='ollama_a',model='llama3.2:3b',case_count=1,selection_seed='claim-check',max_output_tokens=256)
        old_token=store.begin_attempt(run_id,request)
        try:
            store.finish_attempt(run_id,'error','Intentional claim transition; no inference',claim_token=old_token)
            new_token=store.begin_attempt(run_id,request,resume=True)
            store.finish_attempt(run_id,'error','Stale worker',claim_token=old_token)
            with store.connection() as connection:
                actual=connection.execute('SELECT status,claim_token,error FROM llmregression.attempts WHERE run_id=%s',(run_id,)).fetchone()
            self.assertEqual(actual,('running',new_token,None))
            store.finish_attempt(run_id,'error','Claim test completed; zero model requests',claim_token=new_token)
        finally:
            store.finish_attempt(run_id,'error','Claim test cleanup; zero model requests')

    def test_ordered_migrations_are_idempotent(self):
        store=configured_store()
        self.assertIsNotNone(store)
        store.initialize()
        before=store.health()
        store.initialize()
        self.assertEqual(store.health(),before)
        self.assertEqual(before['schema_version'],migrations()[-1][0])

    def test_transaction_rolls_back_on_exception(self):
        store=configured_store()
        store.initialize()
        id='transaction_check_'+uuid.uuid4().hex
        with self.assertRaises(ValueError):
            with store.connection() as c:
                c.execute("INSERT INTO llmregression.attempts(run_id,request,status) VALUES(%s,'{}','error')",(id,))
                raise ValueError('Abort this real database transaction')
        with store.connection() as c:
            self.assertIsNone(c.execute('SELECT 1 FROM llmregression.attempts WHERE run_id=%s',(id,)).fetchone())

    @unittest.skipUnless(os.getenv('LLMREGRESSION_ISOLATED_TESTS')=='1','Checksum fault only in an isolated database')
    def test_applied_migration_checksum_mismatch_is_rejected(self):
        store=configured_store()
        store.initialize()
        original=migrations()[0][2]
        try:
            with store.connection() as c:
                c.execute("UPDATE llmregression.schema_migrations SET sha256='' WHERE version=1")
            with self.assertRaises(DatabaseError):
                store.health()
            with self.assertRaises(DatabaseError):
                store.initialize()
        finally:
            with store.connection() as c:
                c.execute('UPDATE llmregression.schema_migrations SET sha256=%s WHERE version=1',(original,))
        self.assertEqual(store.health()['schema_version'],migrations()[-1][0])
