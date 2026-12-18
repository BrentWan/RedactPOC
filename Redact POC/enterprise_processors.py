"""Adapters for the existing item processors; not connected to a live runner."""

from audit_log import AuditLog
from copy_working_item import CopyApi
from evaluate_staged_document import WorkingDownload
from enterprise_worker import EnterpriseWorkerError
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

    def _audit(self, claim):
        return AuditLog(self.graph, self.settings, processing_mode="Enterprise",
                        enterprise_run_id=claim.run_id, enterprise_job_id=claim.job_id)

    def _clients(self):
        site_url = self.settings["site_url"]
        return (CopyApi(self.graph, site_url), WorkingDownload(self.graph, site_url),
                NewFileUpload(self.graph, site_url))

    def document(self, claim, rules, lists):
        if claim.kind != "document":
            raise EnterpriseWorkerError("The claim is not a document")
        audit = self._audit(claim)
        audit.ensure_document_clear(claim.source["list_item_id"])
        copy_api, downloader, uploader = self._clients()
        return process_document_chain(
            self.graph, copy_api, downloader, uploader, audit, self.site_id, self.libraries,
            self.source_columns, self.working_columns, self.settings, rules, lists,
            claim.source, self.existing_documents)

    def email(self, claim, rules, lists):
        if claim.kind != "email":
            raise EnterpriseWorkerError("The claim is not an email")
        audit = self._audit(claim)
        audit.ensure_email_clear(claim.source["message_id"])
        copy_api, downloader, uploader = self._clients()
        return process_email(
            self.graph, copy_api, downloader, uploader, MailMime(self.graph, self.settings),
            audit, self.site_id, self.libraries, self.working_columns, self.settings,
            rules, lists, claim.source)
