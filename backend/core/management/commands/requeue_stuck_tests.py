from django.core.management.base import BaseCommand, CommandError

from core.services.queue_recovery import find_stuck_tests, requeue_tests


class Command(BaseCommand):
    help = (
        "Re-enqueue tests stuck in pending/processing (not updated for --older-than minutes) "
        "whose staged upload is still in S3. Intended to be run periodically by an external scheduler. "
        "--older-than must exceed the worst-case queue wait plus pipeline duration: updated_at is set at "
        "enqueue/requeue and when a worker picks the row up, so a longer broker backlog would make the sweep "
        "re-queue live deliveries."
    )

    def add_arguments(self, parser):
        parser.add_argument("--older-than", type=int, default=30, help="Minutes since last update (default 30).")
        parser.add_argument("--limit", type=int, default=100, help="Max tests to requeue per run (default 100).")
        parser.add_argument("--dry-run", action="store_true", help="Report what would be requeued; change nothing.")

    def handle(self, *args, **options):
        older_than = options["older_than"]
        limit = options["limit"]
        if older_than <= 0:
            raise CommandError("--older-than must be a positive number of minutes.")
        if limit <= 0:
            raise CommandError("--limit must be a positive integer.")

        tests = list(find_stuck_tests(older_than)[:limit])

        if options["dry_run"]:
            ids = ", ".join(str(t.id) for t in tests)
            self.stdout.write(
                f"Dry run: {len(tests)} candidate(s) (S3 staged-upload check skipped in dry-run). ids=[{ids}]"
            )
            return

        result = requeue_tests(tests, reset_attempts=False, require_unchanged=True)
        self.stdout.write(
            f"Requeued stuck tests: restarted={result.restarted} missing={result.missing} errors={result.errors}"
        )
        if result.errors:
            raise CommandError(f"{result.errors} test(s) could not be checked in S3; see logs.")
