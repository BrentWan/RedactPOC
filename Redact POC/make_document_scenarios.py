"""Generate fictional Word and Excel POC examples without overwriting files."""
from pathlib import Path

from docx import Document
from docx.shared import Pt
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font


OUTPUT = Path(__file__).resolve().parent.parent / "Synthetic Test Data" / "Document POC scenarios"

DOCUMENTS = [
    (
        "01 - Resident support review.docx",
        "Support review: April Dunning",
        [
            ("Purpose", """This review brings together the observations made by the support
team during the last quarter. April Dunning contributed her views in a conversation
with her key worker and asked that the team continue to offer choices about daily
activities. The review describes arrangements already in place; it does not replace
the current support plan or authorise changes to medication."""),
            ("Daily routine and preferences", """April enjoys listening to the radio in
the morning and usually prefers to choose an activity after breakfast. She likes the
garden group when the weather is fine, but occasionally prefers a quieter afternoon.
Staff should knock, introduce themselves and allow her time to answer before entering
her room. These preferences should be checked with April regularly rather than
assumed to be permanent."""),
            ("Health and follow-up", """The team recorded two occasions on which April
said she felt dizzy when standing. A senior colleague reviewed the incident notes and
contacted Quayside Medical Practice to arrange a discussion. Staff
continued to follow the existing support plan and recorded observations in the usual
restricted record. The practice asked for the relevant notes to be available at the
next appointment; no new treatment is specified in this document."""),
            ("Actions", """The key worker will discuss the review with April and record
any corrections. The service manager will check that the appointment arrangements
are confirmed and that the team knows whom to contact if the agreed plan needs
review. A further meeting will consider her preferences and any updates received
from the practice. This document contains personal and health information."""),
        ],
        [("Owner", "Key worker"), ("Review period", "First quarter"),
         ("Contact", "Quayside Medical Practice")],
    ),
    (
        "02 - Service meeting minutes.docx",
        "Harbour View: service meeting",
        [
            ("Attendees and purpose", """The service manager met with representatives
from the support, activities and facilities teams to review staffing, planned events
and building maintenance. The group agreed that actions should be recorded with
an owner and reviewed at the next monthly meeting. This document is a service-wide
record rather than an individual staff appraisal."""),
            ("Staffing and handover", """The manager described the new shift handover
arrangement. James Joe previously covered the Tuesday afternoon shift, and the
bank team is providing cover while recruitment continues. The remaining discussion
concerned ensuring that every shift has a trained senior and that leave requests
are recorded before the next rota is published."""),
            ("Activities and accessibility", """The activities team reported interest in
an indoor music session and a visit to a local garden. Before dates are confirmed,
the coordinator will check transport availability, seating arrangements and the
number of volunteers. A draft programme will be shared in accessible formats and
residents will be invited to comment before bookings are made."""),
            ("Facilities and follow-up", """The maintenance team will inspect the main
entrance light and provide a quote for a replacement noticeboard. The fire drill
will be scheduled outside the busiest handover period. At the next meeting the
manager will review progress, outstanding actions and any issues that affect
continuity of service. No personal care details were requested for this meeting."""),
        ],
        [("Recruitment", "Manager to provide an update"), ("Activities", "Coordinator to check transport"),
         ("Facilities", "Maintenance to inspect entrance")],
    ),
    (
        "03 - Service continuity plan.docx",
        "Harbour View: service continuity plan",
        [
            ("Overview", """This plan describes how the service will maintain essential
coordination during a short interruption to normal working arrangements. It is
intended for managers and on-duty coordinators. Individual support arrangements
remain in separate, appropriately restricted records and should be consulted by
authorised staff when needed."""),
            ("Communication", """The manager will identify a single point of contact for
the incident and agree how staff will receive updates. Team members should report
the impact on transport, supplies and the building rather than circulating
unverified information. Updates should state the time of the next review and
clearly identify any decisions that remain provisional."""),
            ("Resources", """The coordinator will check the availability of the minibus,
basic supplies and an accessible meeting space. Where a planned activity cannot
take place, the team will consider an alternative and communicate the change.
Purchases outside the ordinary budget must follow the existing approval process."""),
            ("Recovery and review", """When normal arrangements resume, the manager
will collect the action log, confirm any outstanding tasks and arrange a short
review. The review should identify what worked, which contacts need updating
and whether the service continuity plan should be revised. Personal case records
should not be copied into the general action log."""),
        ],
        [("Communication", "Manager"), ("Transport and supplies", "Coordinator"),
         ("Post-incident review", "Manager")],
    ),
]


def create_document(path, title, sections, rows):
    document = Document()
    document.add_heading(title, 0)
    document.add_paragraph("")
    for heading, text in sections:
        document.add_heading(heading, level=1)
        document.add_paragraph(" ".join(text.split()))
    document.add_heading("Action summary", level=1)
    table = document.add_table(rows=1, cols=2)
    table.style = "Table Grid"
    table.rows[0].cells[0].text = "Item"
    table.rows[0].cells[1].text = "Details"
    for left, right in rows:
        cells = table.add_row().cells
        cells[0].text, cells[1].text = left, right
    document.sections[0].footer.paragraphs[0].text = ""
    document.styles["Normal"].font.size = Pt(11)
    document.save(path)


def finish_sheet(sheet):
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for column in sheet.columns:
        sheet.column_dimensions[column[0].column_letter].width = 28
        for cell in column:
            cell.alignment = Alignment(vertical="top", wrap_text=True)


def create_rota(path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Current rota"
    for row in [
        ("Week", "Shift", "Assigned team", "Purpose", "Handover notes"),
        ("Week 1", "Monday morning", "Team A", "General support", "Confirm transport before activities"),
        ("Week 1", "Tuesday afternoon", "Bank team", "General support", "Check service noticeboard"),
        ("Week 1", "Wednesday morning", "Team B", "General support", "Prepare for fire drill"),
        ("Week 1", "Thursday afternoon", "Team C", "Activities", "Review garden group transport"),
        ("Week 1", "Friday morning", "Team A", "General support", "Confirm weekend handover"),
        ("Week 2", "Monday morning", "Team B", "General support", "Review supplies and deliveries"),
        ("Week 2", "Tuesday afternoon", "Bank team", "General support", "Recruitment cover continues"),
        ("Week 2", "Wednesday morning", "Team C", "General support", "Update the training calendar"),
        ("Week 2", "Thursday afternoon", "Team A", "Activities", "Check accessibility of venue"),
        ("Week 2", "Friday morning", "Team B", "General support", "Review outstanding actions"),
    ]:
        sheet.append(row)
    finish_sheet(sheet)
    archive = workbook.create_sheet("Previous staffing")
    for row in [
        ("Shift", "Previous staff member", "Change", "Context"),
        ("Tuesday afternoon", "James Joe", "Now covered by bank team",
         "Historic planning entry retained while the replacement rota is checked."),
        ("Wednesday morning", "Team B", "No change", "Earlier team assignment."),
    ]:
        archive.append(row)
    finish_sheet(archive)
    archive.sheet_state = "hidden"
    notes = workbook.create_sheet("Planning notes")
    notes.append(("Topic", "Notes"))
    notes.append(("Scope", "Rota for planning; no individual care instructions."))
    notes.append(("Recruitment", "Review bank cover after the next recruitment meeting."))
    notes.append(("Handover", "Confirm that training and evacuation responsibilities are covered."))
    finish_sheet(notes)
    workbook.save(path)


def create_review_log(path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Review log"
    for row in [
        ("Review", "Person", "Topic", "Observation", "Follow-up"),
        ("Review 01", "April Dunning", "Activities",
         "Enjoys the garden group and chooses activities after breakfast.", "Check preferences next quarter."),
        ("Review 02", "April Dunning", "Health",
         "Dizziness when standing was recorded; the practice was contacted.",
         "Review the existing support plan with the authorised team."),
        ("Review 03", "April Dunning", "Communication",
         "Prefers staff to knock and introduce themselves.", "Confirm this remains her preference."),
        ("Review 04", "Resident J.K.", "Activities",
         "Interested in music and accessible transport.", "Ask for feedback on the programme."),
        ("Review 05", "Resident J.K.", "Communication",
         "Prefers written notices in large print.", "Check the format of the next notice."),
        ("Review 06", "April Dunning", "Daily routine",
         "Prefers a quieter afternoon after a busy group session.", "Offer choices on the day."),
    ]:
        sheet.append(row)
    finish_sheet(sheet)
    summary = workbook.create_sheet("Summary")
    for row in [
        ("Measure", "Value", "Explanation"),
        ("Records", "=COUNTA('Review log'!A2:A7)", "Count of review entries"),
        ("Health entries", "=COUNTIF('Review log'!C2:C7,\"Health\")", "Entries classified as health"),
        ("Note", "Review summary", "Formula results depend on the spreadsheet application recalculating."),
    ]:
        summary.append(row)
    finish_sheet(summary)
    workbook.save(path)


def main():
    OUTPUT.mkdir(parents=True, exist_ok=False)
    for filename, title, sections, rows in DOCUMENTS:
        create_document(OUTPUT / filename, title, sections, rows)
    create_rota(OUTPUT / "04 - Staff rota with historical sheet.xlsx")
    create_review_log(OUTPUT / "05 - Resident review log.xlsx")
    print(f"Created 3 Word documents and 2 Excel workbooks in {OUTPUT}")


if __name__ == "__main__":
    main()
