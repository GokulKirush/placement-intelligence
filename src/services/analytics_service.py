"""Student performance analytics service (measured metrics + cached AI interpretation)."""

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from src.db.models import ROUND_TYPES, DriveRound, PlacementDrive
from src.db.repositories import (
    AIRecommendationRepository,
    PlacementDriveRepository,
    PrepProgressRepository,
)
from src.schemas.analytics import (
    DriveParticipationStats,
    MockCategoryStat,
    MockTestTrendPoint,
    PerformanceAIInterpretation,
    RoundTrendPoint,
    RoundTypeStat,
    StrengthWeaknessFinding,
    StudentPerformanceReport,
)
from src.services.gemini_service import GeminiPlacementService

PERF_CACHE_PREFIX = "perf:"


class AnalyticsError(Exception):
    """Raised when performance analytics or AI interpretation cannot proceed."""


def _utc_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _round_event_timestamp(rnd: DriveRound, drive: PlacementDrive) -> datetime:
    return _utc_dt(rnd.scheduled_at or drive.drive_date or rnd.updated_at or drive.created_at)


class AnalyticsService:
    """Computes student-scoped measured placement analytics and cached AI interpretations."""

    @staticmethod
    def compute_performance_report(
        session: Session, *, student_id: int
    ) -> StudentPerformanceReport:
        drives = PlacementDriveRepository.list_for_student(
            session, student_id, include_archived=True, include_dismissed=False
        )
        mock_tests = PrepProgressRepository.list_mock_tests_for_student(session, student_id)

        participation = DriveParticipationStats(
            total_drives=len(drives),
            verified_drives=sum(1 for d in drives if d.review_status == "verified"),
            needs_review_drives=sum(1 for d in drives if d.review_status == "needs_review"),
            registered_count=sum(1 for d in drives if d.registration_status == "registered"),
            opted_out_count=sum(1 for d in drives if d.registration_status == "opted_out"),
            not_registered_count=sum(
                1 for d in drives if d.registration_status == "not_registered"
            ),
            attended_count=sum(1 for d in drives if d.attendance_status == "attended"),
            not_attended_count=sum(1 for d in drives if d.attendance_status == "not_attended"),
            pending_attendance_count=sum(
                1 for d in drives if d.attendance_status == "pending"
            ),
            selected_count=sum(1 for d in drives if d.final_outcome == "selected"),
            rejected_count=sum(1 for d in drives if d.final_outcome == "rejected"),
            ongoing_count=sum(1 for d in drives if d.final_outcome == "ongoing"),
            withdrawn_count=sum(1 for d in drives if d.final_outcome == "withdrawn"),
        )

        overall_counts = {"cleared": 0, "failed": 0, "pending": 0, "not_attended": 0}
        by_type: dict[str, dict[str, int]] = defaultdict(
            lambda: {"cleared": 0, "failed": 0, "pending": 0, "not_attended": 0}
        )
        decided_events: list[tuple[datetime, int, PlacementDrive, DriveRound]] = []

        for drive in drives:
            for rnd in drive.rounds:
                status = rnd.result_status
                if status in overall_counts:
                    overall_counts[status] += 1
                    by_type[rnd.round_type][status] += 1
                if status in ("cleared", "failed"):
                    decided_events.append((_round_event_timestamp(rnd, drive), rnd.id, drive, rnd))

        decided_total = overall_counts["cleared"] + overall_counts["failed"]
        overall_pass_rate = (
            round(100.0 * overall_counts["cleared"] / decided_total, 1)
            if decided_total > 0
            else None
        )

        ordered_types = list(ROUND_TYPES) + [
            t for t in sorted(by_type.keys()) if t not in ROUND_TYPES
        ]
        round_type_stats: list[RoundTypeStat] = []
        for rtype in ordered_types:
            counts = by_type.get(rtype)
            if not counts:
                continue
            total_r = sum(counts.values())
            decided_r = counts["cleared"] + counts["failed"]
            rate_r = round(100.0 * counts["cleared"] / decided_r, 1) if decided_r > 0 else None
            round_type_stats.append(
                RoundTypeStat(
                    round_type=rtype,
                    total_rounds=total_r,
                    cleared=counts["cleared"],
                    failed=counts["failed"],
                    pending=counts["pending"],
                    not_attended=counts["not_attended"],
                    decided_count=decided_r,
                    pass_rate_pct=rate_r,
                )
            )

        decided_events.sort(key=lambda item: (item[0], item[1]))
        round_trends: list[RoundTrendPoint] = []
        cum_cleared = 0
        for idx, (ts, _rid, drive, rnd) in enumerate(decided_events, start=1):
            if rnd.result_status == "cleared":
                cum_cleared += 1
            round_trends.append(
                RoundTrendPoint(
                    timestamp=ts,
                    company_name=drive.company_name,
                    round_name=rnd.round_name,
                    round_type=rnd.round_type,
                    result_status=rnd.result_status,
                    cumulative_pass_rate_pct=round(100.0 * cum_cleared / idx, 1),
                )
            )

        # Mock-test aggregates (measured only when recorded)
        mock_trends: list[MockTestTrendPoint] = []
        by_mock_cat: dict[str, list[float]] = defaultdict(list)
        for mt in mock_tests:
            pct = round(float(mt.percentage), 1)
            by_mock_cat[mt.category].append(pct)
            mock_trends.append(
                MockTestTrendPoint(
                    taken_at=_utc_dt(mt.taken_at),
                    test_name=mt.test_name,
                    category=mt.category,
                    score=float(mt.score),
                    max_score=float(mt.max_score),
                    percentage=pct,
                )
            )

        mock_avg = (
            round(sum(pt.percentage for pt in mock_trends) / len(mock_trends), 1)
            if mock_trends
            else None
        )
        mock_cat_stats = [
            MockCategoryStat(
                category=cat,
                test_count=len(scores),
                avg_percentage=round(sum(scores) / len(scores), 1),
                best_percentage=max(scores),
                latest_percentage=scores[-1],
            )
            for cat, scores in sorted(by_mock_cat.items())
        ]

        findings = AnalyticsService._derive_findings(round_type_stats, mock_cat_stats)

        snapshot_payload = {
            "participation": participation.model_dump(),
            "overall_round_counts": overall_counts,
            "round_type_stats": [s.model_dump() for s in round_type_stats],
            "mock_avg_percentage": mock_avg,
            "mock_category_stats": [m.model_dump() for m in mock_cat_stats],
        }
        snapshot_hash = hashlib.sha256(
            json.dumps(snapshot_payload, sort_keys=True).encode("utf-8")
        ).hexdigest()

        return StudentPerformanceReport(
            has_any_drives=len(drives) > 0,
            has_decided_rounds=decided_total > 0,
            has_mock_tests=len(mock_trends) > 0,
            participation=participation,
            overall_round_counts=overall_counts,
            overall_round_pass_rate_pct=overall_pass_rate,
            round_type_stats=round_type_stats,
            round_trends=round_trends,
            mock_test_count=len(mock_trends),
            mock_avg_percentage=mock_avg,
            mock_category_stats=mock_cat_stats,
            mock_trends=mock_trends,
            findings=findings,
            snapshot_hash=snapshot_hash,
        )

    @staticmethod
    def _derive_findings(
        round_type_stats: list[RoundTypeStat],
        mock_cat_stats: list[MockCategoryStat],
    ) -> list[StrengthWeaknessFinding]:
        findings: list[StrengthWeaknessFinding] = []
        for stat in round_type_stats:
            if stat.decided_count == 0 or stat.pass_rate_pct is None:
                findings.append(
                    StrengthWeaknessFinding(
                        category=stat.round_type,
                        source="rounds",
                        status="insufficient_data",
                        evidence=(
                            f"{stat.total_rounds} round(s) recorded, but none have cleared/failed "
                            f"results yet (pending: {stat.pending}, not attended: {stat.not_attended})."
                        ),
                    )
                )
            elif stat.pass_rate_pct >= 70.0:
                findings.append(
                    StrengthWeaknessFinding(
                        category=stat.round_type,
                        source="rounds",
                        status="strength",
                        evidence=(
                            f"Cleared {stat.cleared}/{stat.decided_count} decided rounds "
                            f"({stat.pass_rate_pct:.1f}%)."
                        ),
                    )
                )
            elif stat.pass_rate_pct < 60.0:
                findings.append(
                    StrengthWeaknessFinding(
                        category=stat.round_type,
                        source="rounds",
                        status="weakness",
                        evidence=(
                            f"Cleared {stat.cleared}/{stat.decided_count} decided rounds "
                            f"({stat.pass_rate_pct:.1f}%, failed {stat.failed})."
                        ),
                    )
                )
            else:
                findings.append(
                    StrengthWeaknessFinding(
                        category=stat.round_type,
                        source="rounds",
                        status="neutral",
                        evidence=(
                            f"Cleared {stat.cleared}/{stat.decided_count} decided rounds "
                            f"({stat.pass_rate_pct:.1f}%)."
                        ),
                    )
                )

        for mstat in mock_cat_stats:
            if mstat.avg_percentage >= 75.0:
                status = "strength"
            elif mstat.avg_percentage < 60.0:
                status = "weakness"
            else:
                status = "neutral"
            findings.append(
                StrengthWeaknessFinding(
                    category=mstat.category,
                    source="mock_tests",
                    status=status,
                    evidence=(
                        f"Avg {mstat.avg_percentage:.1f}% across {mstat.test_count} mock test(s) "
                        f"(best {mstat.best_percentage:.1f}%, latest {mstat.latest_percentage:.1f}%)."
                    ),
                )
            )
        return findings

    @staticmethod
    def get_cached_ai_interpretation(
        session: Session, *, student_id: int, snapshot_hash: str
    ) -> tuple[PerformanceAIInterpretation, str, datetime] | None:
        cached = AIRecommendationRepository.get_latest_for_student(
            session, student_id, snapshot_hash=f"{PERF_CACHE_PREFIX}{snapshot_hash}"
        )
        if not cached:
            return None
        parsed = PerformanceAIInterpretation.model_validate(cached.payload_json)
        return parsed, cached.model_used, _utc_dt(cached.created_at)

    @staticmethod
    def generate_ai_interpretation(
        session: Session,
        *,
        student_id: int,
        report: StudentPerformanceReport,
        gemini_service: GeminiPlacementService | None,
        force_refresh: bool = False,
    ) -> tuple[PerformanceAIInterpretation, str, datetime, bool]:
        """Generate or return cached AI interpretation of measured performance metrics."""
        if not report.has_decided_rounds and not report.has_mock_tests:
            raise AnalyticsError(
                "Insufficient measured performance data: record at least one cleared/failed "
                "placement round or mock test before generating an AI interpretation."
            )

        cache_key = f"{PERF_CACHE_PREFIX}{report.snapshot_hash}"
        if not force_refresh:
            cached = AnalyticsService.get_cached_ai_interpretation(
                session, student_id=student_id, snapshot_hash=report.snapshot_hash
            )
            if cached is not None:
                interp, model_used, created_at = cached
                return interp, model_used, created_at, True

        if gemini_service is None:
            raise AnalyticsError(
                "Gemini API key is not configured. Configure GEMINI_API_KEY in .env "
                "to generate AI performance interpretations."
            )

        anonymized_metrics = {
            "participation": report.participation.model_dump(),
            "overall_round_counts": report.overall_round_counts,
            "overall_round_pass_rate_pct": report.overall_round_pass_rate_pct,
            "round_type_stats": [s.model_dump() for s in report.round_type_stats],
            "mock_test_count": report.mock_test_count,
            "mock_avg_percentage": report.mock_avg_percentage,
            "mock_category_stats": [m.model_dump() for m in report.mock_category_stats],
            "rule_findings": [f.model_dump() for f in report.findings],
        }
        prompt = (
            "You are analyzing a college student's MEASURED placement performance statistics.\n"
            "Rules:\n"
            "- Rely ONLY on the exact numbers provided below.\n"
            "- Never invent scores, companies, percentages, or trends not in the JSON.\n"
            "- Clearly note small sample sizes or categories with 0 decided rounds.\n"
            "- Do NOT generate a multi-day study plan or generic syllabus.\n\n"
            f"Measured Metrics JSON:\n{json.dumps(anonymized_metrics, indent=2)}"
        )
        interpretation = gemini_service.generate_structured(
            prompt, PerformanceAIInterpretation
        )
        saved = AIRecommendationRepository.create(
            session,
            student_id=student_id,
            input_snapshot_hash=cache_key,
            payload_json=interpretation.model_dump(),
            model_used=gemini_service.model_name,
        )
        session.flush()
        return interpretation, saved.model_used, _utc_dt(saved.created_at), False
