from django.core.management.base import BaseCommand, CommandError

from backend.api.icea_patient_key import backfill_patient_keys


class Command(BaseCommand):
    help = 'Stage ICEA patient keys; dry-run unless --apply. No payload or receipt changes.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        try:
            counts = backfill_patient_keys(apply=options['apply'])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        mode = 'applied' if options['apply'] else 'dry-run'
        for model_name, (eligible, skipped) in counts.items():
            self.stdout.write(f'{mode} {model_name}: eligible={eligible} skipped={skipped}')
