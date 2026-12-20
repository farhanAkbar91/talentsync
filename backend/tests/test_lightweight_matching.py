"""Tests for lightweight CV–Job Matching mode (EMBEDDINGS_ENABLED=false),
atomic match_results upsert, concurrent /compatibility + /gap requests, and
sanitized DB error handling (IntegrityError 409 vs DBAPIError 503).
"""

from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.ai.matching import scorer
from app.core.config import Settings
from app.core.errors import register_error_handlers
from app.db.session import get_db, get_session_factory
from app.main import create_app
from app.models.ai import CvEmbedding, JobEmbedding, MatchResult
from app.services import embedding_service, match_service, recommendation_service
from tests.helpers import create_job, make_candidate, make_hr_with_company
from tests.test_embedding import _seed_company, _seed_user
from tests.test_extraction_api import CV_LINES, get_extraction, make_multiline_pdf, upload_cv
from tests.test_matching import _job, _payload, _persist_skills, _seed_cv_primary
from tests.test_recommendation import SKILLS_FULL, SKILLS_NONE, SKILLS_PARTIAL, _seed_rec_job


def _lightweight_settings(**overrides) -> Settings:
    defaults = dict(
        app_env="test",
        embeddings_enabled=False,
        embedding_prewarm_sync=False,
        match_weights=(0.40, 0.30, 0.20, 0.10),
        embedding_model="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _forbid_embedder(*_args, **_kwargs):
    raise AssertionError("get_embedder() must NEVER be called when EMBEDDINGS_ENABLED=false")


class TestLightweightScoring:
    def test_score_pair_renormalizes_weights_without_semantic(self, monkeypatch):
        monkeypatch.setattr(embedding_service, "get_embedder", _forbid_embedder)
        scorer.set_title_encoder(None)

        result = scorer.score_pair(
            cv_payload=_payload(),
            job=_job(),
            cv_vec=None,
            job_vec=None,
            job_title_vec=None,
            candidate_slugs={"sql", "python"},
            explicit_slugs={"sql", "python"},
            weights=(0.40, 0.30, 0.20, 0.10),
            taxonomy_related={},
            use_title_embeddings=False,
        )

        # semantic is 0.0 placeholder, NOT weighted into overall.
        assert result["factors"]["semantic"] == 0.0
        assert result["top_experiences"] == []

        f_skill = result["factors"]["skill_coverage"]
        f_exp = result["factors"]["experience"]
        f_edu = result["factors"]["education"]
        # Normalized remaining weights: 0.30/0.60, 0.20/0.60, 0.10/0.60.
        expected = (0.5 * f_skill) + ((0.2 / 0.6) * f_exp) + ((0.1 / 0.6) * f_edu)
        assert result["overall"] == pytest.approx(expected, abs=0.01)

    def test_experience_not_penalized_when_title_embeddings_disabled(self):
        years_have = scorer.compute_years_have(_payload())
        years_req = scorer.compute_years_required(_job())
        expected_ratio = min(years_have, float(years_req)) / max(float(years_req), 1.0)
        expected_exp = 100.0 * max(0.0, min(1.0, expected_ratio))

        f_exp, top_exp = scorer.evaluate_experience(
            _payload(), _job(), job_title_vec=None, use_title_embeddings=False
        )
        assert f_exp == pytest.approx(expected_exp, abs=0.01)
        assert top_exp == []

    def test_effective_weights_and_model_version(self):
        settings = _lightweight_settings()
        w = match_service.effective_weights(settings, semantic_available=False)
        assert w[0] == 0.0
        assert sum(w) == pytest.approx(1.0)
        assert w[1] == pytest.approx(0.5)
        assert w[2] == pytest.approx(1.0 / 3.0)
        assert w[3] == pytest.approx(1.0 / 6.0)

        mv = match_service.build_model_version(settings)
        assert mv.startswith("m4v1|emb:none|w:0-50-33-17|")


class TestLightweightMatchingServices:
    def test_recommendations_disabled_embeddings_missing_vectors(
        self, db_session, seeded_taxonomy, monkeypatch
    ):
        monkeypatch.setattr(embedding_service, "get_embedder", _forbid_embedder)
        recommendation_service.reset_recommendation_cache()

        user = _seed_user(db_session, "lw-rec@example.dev")
        cv = _seed_cv_primary(db_session, user, confirmed=True)
        _persist_skills(db_session, user, cv)
        hr = _seed_user(db_session, "lw-rec-hr@example.dev", role="hr")
        company = _seed_company(db_session, hr)

        job_full = _seed_rec_job(db_session, hr, company, skills=SKILLS_FULL)
        job_partial = _seed_rec_job(db_session, hr, company, skills=SKILLS_PARTIAL)
        job_none = _seed_rec_job(db_session, hr, company, skills=SKILLS_NONE)

        settings = _lightweight_settings()
        result = recommendation_service.recommend_jobs(db_session, user, settings)

        assert result["total"] == 3
        assert [item["job_id"] for item in result["items"]] == [
            job_full.id,
            job_partial.id,
            job_none.id,
        ]
        assert db_session.scalars(select(CvEmbedding)).all() == []
        assert db_session.scalars(select(JobEmbedding)).all() == []
        assert "emb:none" in result["model_version"]

    def test_compatibility_and_gap_without_embeddings(
        self, db_session, seeded_taxonomy, monkeypatch
    ):
        monkeypatch.setattr(embedding_service, "get_embedder", _forbid_embedder)

        user = _seed_user(db_session, "lw-compat@example.dev")
        cv = _seed_cv_primary(db_session, user, confirmed=True)
        _persist_skills(db_session, user, cv)
        hr = _seed_user(db_session, "lw-compat-hr@example.dev", role="hr")
        company = _seed_company(db_session, hr)
        job = _seed_rec_job(db_session, hr, company, skills=SKILLS_PARTIAL)

        settings = _lightweight_settings()
        res = match_service.compute_match(db_session, user, job.id, settings)

        assert res["weights"]["semantic"] == 0.0
        assert sum(res["weights"].values()) == pytest.approx(1.0, abs=0.001)
        assert "kesesuaian semantik" not in res["explanation"].lower()
        assert "matrix" in res["gap"]
        assert "items" in res["gap"]
        assert "learning_suggestions" in res["gap"]
        assert db_session.scalars(select(CvEmbedding)).all() == []
        assert db_session.scalars(select(JobEmbedding)).all() == []

    def test_atomic_persist_match_result_upsert_updates_single_row(
        self, db_session, seeded_taxonomy, monkeypatch
    ):
        monkeypatch.setattr(embedding_service, "get_embedder", _forbid_embedder)

        user = _seed_user(db_session, "lw-upsert@example.dev")
        cv = _seed_cv_primary(db_session, user, confirmed=True)
        _persist_skills(db_session, user, cv)
        hr = _seed_user(db_session, "lw-upsert-hr@example.dev", role="hr")
        company = _seed_company(db_session, hr)
        job = _seed_rec_job(db_session, hr, company, skills=SKILLS_FULL)

        settings = _lightweight_settings()
        mv = match_service.build_model_version(settings)
        dummy_result = {
            "overall": 55.0,
            "factors": {
                "semantic": 0.0,
                "skill_coverage": 60.0,
                "experience": 50.0,
                "education": 50.0,
            },
            "matched": [],
            "missing": [],
            "top_experiences": [],
        }
        match_service._persist_match_result(db_session, cv.id, job.id, mv, dummy_result, "first")
        db_session.commit()

        dummy_result_2 = dict(dummy_result, overall=88.5)
        match_service._persist_match_result(db_session, cv.id, job.id, mv, dummy_result_2, "second")
        db_session.commit()

        rows = db_session.scalars(
            select(MatchResult).where(
                MatchResult.cv_id == cv.id,
                MatchResult.job_id == job.id,
                MatchResult.model_version == mv,
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].overall == pytest.approx(88.5)
        assert rows[0].explanation == "second"


class TestConcurrentCompatibilityAndGap:
    def test_parallel_compatibility_and_gap_requests_succeed(
        self, db_engine, db_session, seeded_taxonomy, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(embedding_service, "get_embedder", _forbid_embedder)
        settings = _lightweight_settings(uploads_dir=str(tmp_path / "uploads"))
        app = create_app(settings)
        factory: sessionmaker[Session] = sessionmaker(
            bind=db_engine, autoflush=False, expire_on_commit=False
        )

        def override_get_db():
            db = factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_session_factory] = lambda: factory

        with TestClient(app) as client:
            _hr_reg, hr_headers, _company = make_hr_with_company(client, "lw-conc-hr@example.dev")
            job = create_job(
                client,
                hr_headers,
                title="Backend Engineer",
                description="Build APIs. Pengalaman 2+ tahun.",
                skills=[
                    {"name": "Python", "required": True},
                    {"name": "SQL", "required": True},
                ],
            )
            pub_resp = client.post(f"/api/v1/hr/jobs/{job['id']}/publish", headers=hr_headers)
            assert pub_resp.status_code == 200, pub_resp.text
            _reg, cand_headers = make_candidate(client, "lw-conc-cand@example.dev")
            cv = upload_cv(client, cand_headers, make_multiline_pdf(CV_LINES))
            ext = get_extraction(client, cand_headers, cv["id"])
            resp = client.put(
                f"/api/v1/cvs/{cv['id']}/extraction/confirm",
                headers=cand_headers,
                json={"payload": ext["payload"]},
            )
            assert resp.status_code == 200

            def _call(path: str):
                return client.get(path, headers=cand_headers)

            paths = [
                f"/api/v1/jobs/{job['id']}/compatibility",
                f"/api/v1/jobs/{job['id']}/gap",
                f"/api/v1/jobs/{job['id']}/compatibility",
                f"/api/v1/jobs/{job['id']}/gap",
            ]
            with ThreadPoolExecutor(max_workers=4) as pool:
                responses = list(pool.map(_call, paths))

            for r in responses:
                assert r.status_code == 200, r.text

            with factory() as verify_db:
                rows = verify_db.scalars(
                    select(MatchResult).where(MatchResult.job_id == uuid.UUID(job["id"]))
                ).all()
                assert len(rows) == 1


class TestStartupAndErrorHandling:
    def test_startup_skips_prewarm_when_embeddings_disabled(self, monkeypatch):
        called = []
        monkeypatch.setattr("app.main._warm_startup_caches", lambda s: called.append(True))
        app = create_app(_lightweight_settings())
        with TestClient(app):
            assert called == []

    def test_integrity_error_returns_409_and_logs_sanitized_metadata(self, caplog):
        class _FakeDiag:
            constraint_name = "uq_match_results_cv_id"

        class _FakeOrig(Exception):
            sqlstate = "23505"
            diag = _FakeDiag()

        test_app = FastAPI()
        register_error_handlers(test_app)

        @test_app.get("/boom-integrity")
        def _boom_integrity():
            raise IntegrityError(
                "INSERT INTO secret_table VALUES ('secret_val')", {}, _FakeOrig("dup")
            )

        @test_app.get("/boom-dbapi")
        def _boom_dbapi():
            raise OperationalError("SELECT * FROM users", {}, _FakeOrig("connection lost"))

        with caplog.at_level(logging.ERROR, logger="app.core.errors"):
            client = TestClient(test_app, raise_server_exceptions=False)
            r1 = client.get("/boom-integrity")
            r2 = client.get("/boom-dbapi")

        assert r1.status_code == 409
        assert r1.json()["error"]["code"] == "CONFLICT"
        assert r2.status_code == 503
        assert r2.json()["error"]["code"] == "DEPENDENCY_UNAVAILABLE"

        log_text = caplog.text
        assert "sqlstate=23505" in log_text
        assert "constraint=uq_match_results_cv_id" in log_text
        assert "secret_val" not in log_text
        assert "secret_table" not in log_text
