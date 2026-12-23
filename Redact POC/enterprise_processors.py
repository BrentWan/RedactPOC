"""Adapters for the existing item processors; not connected to a live runner."""

from copy_working_item import CopyApi
from enterprise_audit_create import EnterpriseAuditLog
from evaluate_staged_document import WorkingDownload
from enterprise_worker import EnterpriseWorkerError
from enterprise_write_guard import GuardedCopyApi, GuardedGraph, GuardedUploader
from run_document import process_document_chain
from run_email import MailMime, process_email
from save_redacted_document import NewFileUpload


class EnterpriseProcessors:
    def __init__(self, graph, settings, site_id, libraries, source_columns, working_columns,
                 existing_documents):
        self.graph = graph
        self.settings = settings
        self.site_id = site_id
        self.libraries = libraries
        self.source_columns = source_columns
        self.working_columns = working_columns
        self.existing_documents = existing_documents

    def _audit(self, claim, graph=None):
        return EnterpriseAuditLog(graph or self.graph, self.settings, processing_mode="Enterprise",
                                  enterprise_run_id=claim.run_id, enterprise_job_id=claim.job_id)

    def _clients(self, guard):
        site_url = self.settings["site_url"]
        return (GuardedCopyApi(CopyApi(self.graph, site_url), guard),
                WorkingDownload(GuardedGraph(self.graph, guard), site_url),
                GuardedUploader(NewFileUpload(self.graph, site_url), guard))

    @staticmethod
    def _guard(claim):
        guard = getattr(claim, "guard", None)
        if guard is None:
            raise EnterpriseWorkerError("The claim has no write guard; refusing external writes")
        return guard

    def document(self, claim, rules, lists):
        if claim.kind != "document":
            raise EnterpriseWorkerError("The claim is not a document")
        guard = self._guard(claim)
        graph = GuardedGraph(self.graph, guard)
        audit = self._audit(claim, graph)
        audit.ensure_document_clear(claim.source["list_item_id"])
        copy_api, downloader, uploader = self._clients(guard)
        return process_document_chain(
            graph, copy_api, downloader, uploader, audit, self.site_id, self.libraries,
            self.source_columns, self.working_columns, self.settings, rules, lists,
            claim.source, self.existing_documents)

    def email(self, claim, rules, lists):
        if claim.kind != "email":
            raise EnterpriseWorkerError("The claim is not an email")
        guard = self._guard(claim)
        graph = GuardedGraph(self.graph, guard)
        audit = self._audit(claim, graph)
        audit.ensure_email_clear(claim.source["message_id"])
        copy_api, downloader, uploader = self._clients(guard)
        return process_email(
            graph, copy_api, downloader, uploader, MailMime(graph, self.settings),
            audit, self.site_id, self.libraries, self.working_columns, self.settings,
            rules, lists, claim.source)
