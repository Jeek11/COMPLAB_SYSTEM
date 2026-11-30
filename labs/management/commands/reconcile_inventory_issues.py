"""Safely reconcile legacy in-service assets with unresolved linked issues.

Dry run by default; use --apply to make the listed changes. No condition,
assignment, issue record, or maintenance workflow is edited.
"""
from django.core.management.base import BaseCommand
from issues.models import Issue
from labs.models import InventoryItem


class Command(BaseCommand):
    help = 'Review legacy In service equipment with open linked reports; --apply marks them Has issue.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Apply the reviewed status changes.')

    def handle(self, *args, **options):
        active_ids = Issue.objects.active().exclude(asset_id__isnull=True).values('asset_id')
        candidates = InventoryItem.objects.filter(status='in_service', pk__in=active_ids).order_by('pk')
        count = 0
        for item in candidates.iterator():
            count += 1
            self.stdout.write(f'{item.pk}: {item.asset_tag or item.name} ({item.lab.name}) In service -> Has issue')
            if options['apply']:
                InventoryItem.objects.filter(pk=item.pk, status='in_service').update(status='has_issue')
        self.stdout.write(self.style.SUCCESS(
            f'{count} candidate(s) ' + ('updated.' if options['apply'] else 'found; DRY RUN, no changes made.')
        ))
