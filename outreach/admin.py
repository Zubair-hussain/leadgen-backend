from django.contrib import admin

from .models import (HuntLog, LeadAudit, LeadEnrichment, OutreachMessage, ReportSubscriber, SendThrottle,
                     Suppression)


@admin.register(OutreachMessage)
class OutreachMessageAdmin(admin.ModelAdmin):
    list_display = ('to_email', 'subject', 'status', 'dry_run', 'approved_at', 'sent_at', 'owner')
    list_filter = ('status', 'dry_run')
    search_fields = ('to_email', 'subject')
    readonly_fields = ('gmail_message_id', 'gmail_thread_id', 'sent_at', 'approved_at')


@admin.register(Suppression)
class SuppressionAdmin(admin.ModelAdmin):
    list_display = ('email', 'reason', 'owner', 'created_at')
    list_filter = ('reason',)
    search_fields = ('email',)


admin.site.register(SendThrottle)


@admin.register(ReportSubscriber)
class ReportSubscriberAdmin(admin.ModelAdmin):
    list_display = ('email', 'website_url', 'business_name', 'is_active', 'confirmed_at', 'last_sent_at', 'last_score',
                    'last_status')
    list_filter = ('is_active',)
    search_fields = ('email', 'website_url', 'business_name')
    readonly_fields = ('last_sent_at', 'last_attempt_at', 'last_score', 'last_open_ids', 'last_status', 'unsubscribed_at',
                       'confirmed_at', 'confirm_sent_at')


@admin.register(HuntLog)
class HuntLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'category', 'location', 'source', 'saved', 'phone_only')
    list_filter = ('source',)


@admin.register(LeadEnrichment)
class LeadEnrichmentAdmin(admin.ModelAdmin):
    list_display = ('lead', 'contact_name', 'contact_title', 'confidence', 'best_email', 'checked_at')
    list_filter = ('confidence',)


@admin.register(LeadAudit)
class LeadAuditAdmin(admin.ModelAdmin):
    list_display = ('lead', 'kind', 'checked_at')
    list_filter = ('kind',)
    readonly_fields = ('data',)
