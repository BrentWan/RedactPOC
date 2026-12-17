"""Generates a fictional test corpus (documents and .eml emails) for the Redact POC.

All people, services and events are invented. Run:  python make_synthetic_corpus.py
Output goes to 'Synthetic Test Data' one level above this folder, plus synthetic-lists.json here.
"""
import json
import io
import os
from email.message import EmailMessage

from openpyxl import Workbook
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(os.path.dirname(HERE), "Synthetic Test Data")

DOCS = {
    # Former resident, primarily about her, medical content
    r"Services\Harbour View\Residents\April Dunning\GP letter 2019-03.txt": """\
Dr A. Rahman, Quayside Medical Practice, 14 Dock Street
Date: 12 March 2019
Re: Mrs April Dunning, DOB 04/09/1941, Harbour View

Dear Support Team,

Thank you for your referral. I reviewed Mrs Dunning on 8 March following the increase in
falls reported by staff. Blood pressure was 148/92 and she complains of dizziness on
standing. I have reduced her amlodipine from 10mg to 5mg and requested a medication
review at four weeks. Please record any further falls and any confusion in the evenings.
Her diabetes remains well controlled (HbA1c 52). Please continue the current care plan
and contact the surgery on 0141 496 0000 if her condition changes.

Yours sincerely,
Dr A. Rahman
""",
    # Former resident, primarily about her, non-medical
    r"Services\Harbour View\Residents\April Dunning\Life story and preferences.txt": """\
LIFE STORY - APRIL DUNNING
April grew up in Greenock and worked as a seamstress for thirty years. She loves
Scottish country dancing, tea with two sugars, and listening to the radio in the
morning. She likes her room door left open and prefers a bath to a shower. Her niece
visits on Sundays. Staff should always knock and introduce themselves because April
can be startled. Her favourite hymn is "The Lord's My Shepherd".
""",
    # Current resident (no list match), medical
    r"Services\Harbour View\Residents\Current\Care plan review.txt": """\
CARE PLAN REVIEW - Resident J.K.
Mobility: uses a frame indoors, supervision on stairs. Nutrition: soft diet, weight
stable at 61kg. Continence: no concerns. Mood: settled, enjoys the garden club.
Medication: administered by staff, no changes since the last review. Next review due
in three months. Family were updated by telephone and are happy with the plan.
""",
    # Former staff, disciplinary: primarily about him
    r"Services\Harbour View\Staff\HR\Disciplinary outcome - James Joe.txt": """\
STRICTLY CONFIDENTIAL - DISCIPLINARY OUTCOME
Employee: James Joe, Support Worker, Harbour View
Hearing date: 21 May 2021. Panel: Service Manager and HR Adviser.

Allegation: failure to complete medication administration records on three occasions in
April 2021. Finding: the allegation was upheld. Outcome: first written warning, to
remain on file for twelve months. Mr Joe was offered additional medication
training and the right of appeal within five working days. No appeal was received.
""",
    # Former staff mentioned in a wider document: not primarily about him
    r"Services\Harbour View\Admin\Team meeting minutes 2022-02.txt": """\
HARBOUR VIEW TEAM MEETING - 3 February 2022
Present: service manager, seniors, six support workers.

1. Rota: the new rota starts 14 February. James Joe's previous Tuesday shifts will be
   covered by the bank staff until recruitment is complete.
2. Fire safety: the evacuation drill took 4 minutes. All staff to re-read the fire plan.
3. Activities: the garden club needs volunteers for spring planting.
4. Training: moving and handling refreshers are booked for March.
5. Complaints: one complaint received about laundry, resolved with an apology.
""",
    # Generic policy, nothing sensitive
    r"Services\Harbour View\Admin\Fire safety policy.txt": """\
FIRE SAFETY POLICY - HARBOUR VIEW
All staff must know the location of fire exits, extinguishers and the assembly point.
Fire doors must never be wedged open. Weekly alarm tests take place every Wednesday at
10am. Personal emergency evacuation plans are held in the office and reviewed every six
months. In an alarm, staff should check their allocated areas, close doors and report
to the senior on duty at the assembly point. This policy is reviewed annually.
""",
    r"Services\Harbour View\Admin\Spring newsletter.txt": """\
HARBOUR VIEW SPRING NEWSLETTER
Welcome to spring! The garden club is planting sweet peas and tomatoes, and the minibus
trip to the coast is booked for the first Friday in May. Thank you to everyone who took
part in the coffee morning, which raised 212 pounds for the activities fund.
""",
    # Folder marked Don't Share
    r"Services\Harbour View\Don't Share\Board paper - sale strategy.txt": """\
CONFIDENTIAL - NOT FOR ONWARD SHARING
Board paper: options appraisal for the Scottish services. Contains commercial
negotiating positions, valuation ranges and legal advice on the transfer terms.
""",
    r"Services\Harbour View\Don't Share\Archive\Legal advice note.txt": """\
Legal advice note on TUPE obligations. Privileged. This file sits in a child folder
of a Don't Share folder and must therefore also be excluded.
""",
    # Closed service
    r"Services\Archiving and Digital Team\Residents\Handover notes.txt": """\
ARCHIVING AND DIGITAL TEAM - FINAL HANDOVER NOTES
The team closed on 30 June 2018. Outstanding digitisation requests were assigned
to receiving teams and the completed records were placed in the agreed archive.
""",
    r"Services\Archiving and Digital Team\Finance\Final accounts.txt": """\
Archiving and Digital Team final accounts. Income and expenditure to closure, outstanding
creditors settled, petty cash reconciled to nil.
""",
}

def make_falls_log():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Falls log"
    sheet.append(("Date", "Person", "Location", "Observation", "Follow-up"))
    sheet.append(("2019-03-10", "April Dunning", "Lounge", "Felt dizzy when standing.",
                  "Senior informed; observation recorded."))
    sheet.append(("2019-03-11", "April Dunning", "Hallway", "Fall reported by staff.",
                  "Support plan followed; practice contacted."))
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


EMAILS = {
    # Former resident, medical, with an attachment name
    "Emails\\Harbour View mailbox\\RE GP review for April Dunning.eml": dict(
        subject="RE: GP review for April Dunning",
        frm="Harbour View Manager <harbourview.manager@example.org>",
        to="Dr A. Rahman <a.rahman@example-surgery.nhs.example>",
        date="Tue, 12 Mar 2019 09:14:00 +0000",
        body="""\
Dear Dr Rahman,

Thank you for seeing April Dunning last week. Staff have recorded two further falls
since the visit and she was confused in the evening on Sunday. Could the medication
review be brought forward? I have attached the falls log.

Kind regards,
Service Manager

--- Original message ---
From: Dr A. Rahman
Please record any further falls and contact the surgery if her condition changes.
""",
        attachment=("falls log March 2019.xlsx", make_falls_log()),
    ),
    # Former staff, HR
    "Emails\\Harbour View mailbox\\James Joe training.eml": dict(
        subject="Medication training for James Joe",
        frm="HR Adviser <hr@example.org>",
        to="Harbour View Manager <harbourview.manager@example.org>",
        date="Mon, 24 May 2021 14:02:00 +0000",
        body="""\
Hi,

Following the disciplinary outcome, please book James Joe onto the next medication
administration course and confirm the date to HR. Keep the outcome letter in his
personal file only and do not forward it.

Thanks,
HR Adviser
""",
    ),
    # Wider email mentioning a former member of staff in passing
    "Emails\\Harbour View mailbox\\Rota change February.eml": dict(
        subject="Rota change from 14 February",
        frm="Harbour View Manager <harbourview.manager@example.org>",
        to="Harbour View Team <harbourview.team@example.org>",
        date="Fri, 04 Feb 2022 16:45:00 +0000",
        body="""\
Hi all,

The new rota starts on 14 February. James Joe's old Tuesday shifts are covered by the
bank team. Please swap shifts with each other directly and tell a senior. The garden
club also needs two volunteers on Thursday and the fire drill is on Wednesday.

Thanks
""",
    ),
    # Harmless
    "Emails\\Harbour View mailbox\\Minibus trip.eml": dict(
        subject="Minibus trip booked",
        frm="Activities Coordinator <activities@example.org>",
        to="Harbour View Team <harbourview.team@example.org>",
        date="Wed, 20 Apr 2022 10:00:00 +0000",
        body="""\
The coast trip is booked for the first Friday in May. We need three staff and the
minibus leaves at 10:30. Please let me know about any dietary needs.
""",
    ),
}

LISTS = {
    "former_residents": ["April Dunning"],
    "former_staff": ["James Joe"],
    "closed_services": ["Archiving and Digital Team"],
}


def main():
    if os.path.isdir(OUT) and os.listdir(OUT):
        raise FileExistsError(f"Refusing to overwrite existing test data: {OUT}")
    lists_path = os.path.join(HERE, "synthetic-lists.json")
    if os.path.exists(lists_path):
        raise FileExistsError(f"Refusing to overwrite existing file: {lists_path}")
    for rel, text in DOCS.items():
        path = os.path.join(OUT, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    for rel, spec in EMAILS.items():
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"], msg["Date"] = (
            spec["subject"], spec["frm"], spec["to"], spec["date"])
        msg.set_content(spec["body"])
        if "attachment" in spec:
            name, data = spec["attachment"]
            msg.add_attachment(
                data, maintype="application",
                subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                filename=name,
            )
        path = os.path.join(OUT, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(bytes(msg))
    with open(lists_path, "x", encoding="utf-8") as handle:
        json.dump(LISTS, handle, indent=2)
    print(f"Wrote {len(DOCS)} documents and {len(EMAILS)} emails to {OUT}")


if __name__ == "__main__":
    main()
