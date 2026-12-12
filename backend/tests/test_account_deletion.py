import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker


class AccountDeletionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_account_delete.db"
        self.upload_dir = Path(self.tmpdir.name) / "uploads"
        self.upload_dir.mkdir(parents=True, exist_ok=True)

        self.test_engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(self.test_engine, "connect")
        def _enable_sqlite_fk(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        self.TestSessionLocal = sessionmaker(
            bind=self.test_engine,
            autoflush=False,
            autocommit=False,
        )

        import app.main as main_mod
        from app.security import hash_password

        self.main = main_mod
        self.hash_password = hash_password

        main_mod.Base.metadata.create_all(bind=self.test_engine)

        def override_get_db():
            db = self.TestSessionLocal()
            try:
                yield db
            finally:
                db.close()

        self.orig_get_db = main_mod.app.dependency_overrides.get(main_mod.get_db)
        main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
        self.upload_patch = patch.object(main_mod, "UPLOAD_DIR", self.upload_dir)
        self.upload_patch.start()
        self.secret_patch = patch.object(
            main_mod,
            "SECRET_KEY",
            main_mod.SECRET_KEY or "test-secret-key-for-ci-account-deletion",
        )
        self.secret_patch.start()
        self.client = TestClient(main_mod.app)

    def tearDown(self):
        self.secret_patch.stop()
        self.upload_patch.stop()
        if self.orig_get_db is not None:
            self.main.app.dependency_overrides[self.main.get_db] = self.orig_get_db
        else:
            self.main.app.dependency_overrides.pop(self.main.get_db, None)
        self.test_engine.dispose()
        self.tmpdir.cleanup()

    def _seed_full_user(self, email: str, password: str, upload_filename: str, is_bystander: bool = False):
        m = self.main
        file_path = self.upload_dir / upload_filename
        file_path.write_bytes(b"encrypted-test-payload")

        with self.TestSessionLocal() as db:
            user = m.User(
                email=email,
                password_hash=self.hash_password(password),
                role="partner_admin" if not is_bystander else "veteran",
                is_active=True,
                approval_status="approved",
            )
            db.add(user)
            db.flush()

            profile = m.UserProfile(user_id=user.id, first_name="Alex", last_name="Vance", branch="Army")
            db.add(profile)
            db.add(m.AuthToken(user_id=user.id, token="legacy-session-token"))

            conv = m.Conversation(user_id=user.id, title="VA Claim Chat")
            db.add(conv)
            db.flush()
            db.add(m.Message(conversation_id=conv.id, user_id=user.id, role="user", content="Help with claim"))

            doc = m.Document(
                user_id=user.id,
                filename="dd214.pdf",
                doc_type="dd214",
                file_url=f"/uploads/{upload_filename}",
            )
            db.add(doc)
            db.flush()

            db.add(
                m.CareerDocument(
                    user_id=user.id,
                    document_type="resume",
                    title="Operations Manager Resume",
                    content="Sample resume",
                    source_document_id=doc.id,
                )
            )
            db.add(m.Memory(user_id=user.id, title="Graduation", note="Fort Jackson", image_url=f"/uploads/{upload_filename}"))
            db.add(m.MemoryFact(user_id=user.id, category="preference", key="branch", value="Army"))
            db.add(m.Reminder(user_id=user.id, title="VA Appointment"))
            db.add(m.ActivitySearch(user_id=user.id, city="Austin", state="TX", query="veteran coffee"))
            db.add(m.MusicFavorite(user_id=user.id, title="Army Song", url="https://youtube.com/watch?v=123"))
            db.add(m.AdminAuditLog(user_id=user.id, action="profile.updated", details="Alex Vance"))

            if not is_bystander:
                org = m.PartnerOrganization(
                    organization_name="Test Org",
                    contact_name="Alex Vance",
                    email=email,
                )
                db.add(org)
                db.flush()
                db.add(m.PartnerMembership(organization_id=org.id, user_id=user.id, organization_role="owner"))
                db.add(m.PartnerListing(organization_id=org.id, created_by_user_id=user.id, title="Veteran Discount"))
                db.add(m.PlatformSetting(setting_key="test_prompt", setting_value="v1", updated_by=user.id))

                mission = m.AgentMission(
                    mission_uid=f"m-{user.id}",
                    user_id=user.id,
                    title="Benefits Mission",
                    goal="Find VA clinics",
                )
                db.add(mission)
                db.flush()
                step = m.AgentMissionStep(
                    mission_id=mission.id,
                    sequence=1,
                    agent_key="benefits",
                    tool_name="va_search",
                    title="Search VA",
                )
                db.add(step)
                db.flush()
                db.add(m.AgentApproval(mission_id=mission.id, step_id=step.id, user_id=user.id, action_summary="Approve"))
                db.add(m.AgentMissionEvent(mission_id=mission.id, user_id=user.id, event_type="started", message="Started"))
                db.add(m.AgentHandoff(mission_id=mission.id, from_agent="supervisor", to_agent="benefits", reason="Domain"))
                db.add(m.AgentToolRun(mission_id=mission.id, step_id=step.id, agent_key="benefits", tool_name="va_search", status="ok"))
                db.add(m.AgentSource(mission_id=mission.id, step_id=step.id, title="VA.gov"))
                db.add(m.AgentCheckpoint(mission_id=mission.id, step_id=step.id, checkpoint_type="step_done"))
                db.add(m.AgentFeedback(mission_id=mission.id, user_id=user.id, rating=5, useful=True))
                db.add(m.AgentFailure(mission_id=mission.id, step_id=step.id, failure_type="timeout", message="Retried"))

            db.commit()
            user_id = user.id
            token = m.create_access_token(user)

        return user_id, token, file_path

    def test_delete_account_requires_authentication(self):
        res = self.client.delete("/api/account")
        self.assertEqual(res.status_code, 401)

    def test_delete_account_removes_all_user_data_files_and_invalidates_auth(self):
        m = self.main
        target_id, target_token, target_file = self._seed_full_user(
            "delete.me@example.com", "StrongPass2026!", "target_dd214.enc", is_bystander=False
        )
        other_id, other_token, other_file = self._seed_full_user(
            "keep.me@example.com", "OtherPass2026!", "other_dd214.enc", is_bystander=True
        )

        res = self.client.delete(
            "/api/account",
            headers={"Authorization": f"Bearer {target_token}"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["ok"])
        self.assertTrue(res.json()["deleted"])

        # Physical file for deleted user must be removed; bystander's file must remain.
        self.assertFalse(target_file.exists())
        self.assertTrue(other_file.exists())

        # Token must be immediately rejected everywhere after deletion.
        self.assertEqual(
            self.client.get("/auth/me", headers={"Authorization": f"Bearer {target_token}"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.delete("/api/account", headers={"Authorization": f"Bearer {target_token}"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post("/auth/login", json={"email": "delete.me@example.com", "password": "StrongPass2026!"}).status_code,
            401,
        )

        # Bystander authentication and records must remain intact.
        self.assertEqual(
            self.client.get("/auth/me", headers={"Authorization": f"Bearer {other_token}"}).status_code,
            200,
        )

        with self.TestSessionLocal() as db:
            self.assertIsNone(db.get(m.User, target_id))
            self.assertIsNotNone(db.get(m.User, other_id))

            for model in (
                m.UserProfile,
                m.AuthToken,
                m.Conversation,
                m.Message,
                m.Document,
                m.CareerDocument,
                m.Memory,
                m.MemoryFact,
                m.Reminder,
                m.ActivitySearch,
                m.MusicFavorite,
                m.AdminAuditLog,
                m.PartnerMembership,
                m.AgentMission,
                m.AgentApproval,
                m.AgentMissionEvent,
                m.AgentFeedback,
            ):
                self.assertEqual(
                    db.query(model).filter(model.user_id == target_id).count(),
                    0,
                    f"Expected 0 rows left in {model.__tablename__} for deleted user",
                )

            self.assertEqual(db.query(m.PartnerListing).filter(m.PartnerListing.created_by_user_id == target_id).count(), 0)
            self.assertEqual(db.query(m.AgentMissionStep).count(), 0)
            self.assertEqual(db.query(m.AgentFailure).count(), 0)

            setting = db.query(m.PlatformSetting).filter(m.PlatformSetting.setting_key == "test_prompt").first()
            self.assertIsNotNone(setting)
            self.assertIsNone(setting.updated_by)

            self.assertEqual(db.query(m.Document).filter(m.Document.user_id == other_id).count(), 1)
            self.assertEqual(db.query(m.Reminder).filter(m.Reminder.user_id == other_id).count(), 1)

    def test_delete_account_preserves_shared_partner_organization_and_listings(self):
        m = self.main
        with self.TestSessionLocal() as db:
            owner = m.User(
                email="org.owner@example.com",
                password_hash=self.hash_password("OwnerPass2026!"),
                role="partner_admin",
                is_active=True,
                approval_status="approved",
            )
            manager = m.User(
                email="org.manager@example.com",
                password_hash=self.hash_password("ManagerPass2026!"),
                role="partner_manager",
                is_active=True,
                approval_status="approved",
            )
            db.add_all([owner, manager])
            db.flush()

            org = m.PartnerOrganization(
                organization_name="Shared Veteran Org",
                contact_name="Org Owner",
                email="org.owner@example.com",
            )
            db.add(org)
            db.flush()

            db.add(m.PartnerMembership(organization_id=org.id, user_id=owner.id, organization_role="owner"))
            db.add(m.PartnerMembership(organization_id=org.id, user_id=manager.id, organization_role="manager"))
            listing = m.PartnerListing(
                organization_id=org.id,
                created_by_user_id=manager.id,
                title="Shared Org Resource",
                status="published",
            )
            db.add(listing)
            db.commit()

            owner_id = owner.id
            manager_id = manager.id
            org_id = org.id
            listing_id = listing.id
            manager_token = m.create_access_token(manager)

        res = self.client.delete(
            "/api/account",
            headers={"Authorization": f"Bearer {manager_token}"},
        )
        self.assertEqual(res.status_code, 200, res.text)

        with self.TestSessionLocal() as db:
            self.assertIsNone(db.get(m.User, manager_id))
            self.assertIsNotNone(db.get(m.User, owner_id))
            self.assertIsNotNone(db.get(m.PartnerOrganization, org_id))
            preserved_listing = db.get(m.PartnerListing, listing_id)
            self.assertIsNotNone(preserved_listing)
            self.assertEqual(preserved_listing.created_by_user_id, owner_id)

    def test_delete_account_promotes_remaining_member_when_owner_deletes_and_handles_nested_paths(self):
        m = self.main
        nested_dir = self.upload_dir / "nested"
        nested_dir.mkdir(parents=True, exist_ok=True)
        nested_file = nested_dir / "nested_doc.enc"
        nested_file.write_bytes(b"nested-payload")
        outside_file = Path(self.tmpdir.name) / "outside_secret.txt"
        outside_file.write_text("do-not-delete")

        with self.TestSessionLocal() as db:
            owner = m.User(
                email="sole.owner@example.com",
                password_hash=self.hash_password("OwnerPass2026!"),
                role="partner_admin",
                is_active=True,
                approval_status="approved",
            )
            admin_member = m.User(
                email="co.admin@example.com",
                password_hash=self.hash_password("AdminPass2026!"),
                role="partner_admin",
                is_active=True,
                approval_status="approved",
            )
            db.add_all([owner, admin_member])
            db.flush()

            org = m.PartnerOrganization(
                organization_name="Handover Org",
                contact_name="Sole Owner",
                email="sole.owner@example.com",
            )
            db.add(org)
            db.flush()

            db.add(m.PartnerMembership(organization_id=org.id, user_id=owner.id, organization_role="owner"))
            db.add(m.PartnerMembership(organization_id=org.id, user_id=admin_member.id, organization_role="organization_admin"))
            db.add(m.Document(user_id=owner.id, filename="nested.pdf", doc_type="general", file_url="/uploads/nested/nested_doc.enc"))
            db.add(m.Document(user_id=owner.id, filename="traversal.pdf", doc_type="general", file_url="/uploads/../outside_secret.txt"))
            db.commit()

            owner_token = m.create_access_token(owner)
            admin_id = admin_member.id
            org_id = org.id

        res = self.client.delete(
            "/api/account",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertFalse(nested_file.exists())
        self.assertTrue(outside_file.exists())

        with self.TestSessionLocal() as db:
            remaining_membership = (
                db.query(m.PartnerMembership)
                .filter(m.PartnerMembership.organization_id == org_id, m.PartnerMembership.user_id == admin_id)
                .first()
            )
            self.assertIsNotNone(remaining_membership)
            self.assertEqual(remaining_membership.organization_role, "owner")

    def test_delete_account_rolls_back_on_db_error_and_preserves_file(self):
        m = self.main
        target_id, target_token, target_file = self._seed_full_user(
            "rollback@example.com", "StrongPass2026!", "rollback_dd214.enc", is_bystander=True
        )

        with patch("sqlalchemy.orm.Session.commit", side_effect=RuntimeError("simulated DB failure")):
            res = self.client.delete(
                "/api/account",
                headers={"Authorization": f"Bearer {target_token}"},
            )
        self.assertEqual(res.status_code, 500)
        self.assertTrue(target_file.exists())

        with self.TestSessionLocal() as db:
            self.assertIsNotNone(db.get(m.User, target_id))
            self.assertEqual(db.query(m.Document).filter(m.Document.user_id == target_id).count(), 1)


if __name__ == "__main__":
    unittest.main()
