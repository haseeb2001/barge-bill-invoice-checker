import json
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pypdfium2
from openpyxl import load_workbook
from PIL import Image
from streamlit.testing.v1 import AppTest

from core.config import load_config
from core.extract import PDFReadError, PDFTextError, save_pdf_extraction
from core.parse_fields import (
    CREDIT_MEMO_TYPE, DEMURRAGE_TYPE, FREIGHT_TYPE, STORAGE_TYPE,
    parse_credit_memo, parse_demurrage, parse_freight, parse_storage,
)
from core.pdf_preview import render_pdf_page
from core.results_export import export_results


def review_tables(app):
    return [table for table in app.main.dataframe
            if not {"Client job", "AP InvTotal − calculated"}.intersection(table.value.columns)]


def queue_review_click(states, table, row):
    event = states.widgets.add()
    event.id = table.proto.button_click_widgets["Action"]
    event.string_trigger_value.data = json.dumps({"row": row, "label": "Review"})


def click_pdf_preview(app, table, row):
    next(button for button in app.button if str(button.key).startswith("pdf_preview_")).click()
    current = app._tree.get_widget_states()
    # Replay the review click first because AppTest runs the whole script for a dialog button.
    states = type(current)()
    queue_review_click(states, table, row)
    states.widgets.extend(current.widgets)
    app._run(states)


class InvoiceReviewTest(TestCase):
    def setUp(self):
        self.data_dir = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("core.config.DATA_DIR", self.data_dir))

    def test_bundled_inputs_load_on_startup_and_uploads_stay_in_session(self):
        invoices = self.data_dir / "invoices"
        invoices.mkdir()
        (invoices / "bundled.pdf").write_bytes(b"bundled invoice")
        notices = self.data_dir / "notices.csv"
        notice_header = "Barge,Released at destination,Notice sent\n"
        notices.write_text(notice_header + "BAR1,2026-06-27,2026-06-28\n")
        config = load_config()
        config["jobs"]["51219"]["idle_time"]["notice_file"] = str(notices)
        text = (
            "Type: All Purpose Demurrage\nNumber: DA-BUNDLE\nDate: 07/05/26\nContract No.: 51219\n"
            "BAR1 Riverbend 06/07 07:00 06/10 07:00 06/20 07:00 06/27 07:00 3 7 10 8 2 $300.00 $600.00\n"
            "Total: $600.00"
        )

        def read_pages(content):
            invoice = text if content == b"bundled invoice" else (
                text.replace("DA-BUNDLE", "DA-NEW").replace("07/05/26", "09/05/26").replace("BAR1", "BAR2")
            )
            return [{"page": 1, "method": "text", "text": invoice}]

        def load_ap(source):
            number = "DA-BUNDLE" if isinstance(source, Path) else "DA-AP-ONLY"
            return {number: {
                "number": number, "date": date(2026, 7, 5), "total": Decimal(600),
                "job": "3115.006", "description": "", "file": None,
                "entry_gross_totals": {}, "entry_jobs": {}, "entry_attachments": {},
            }}, []

        def upload(app, key, files):
            next(picker for picker in app.sidebar.get("file_uploader") if picker.key == key).set_value(files).run()

        def billable(app):
            return next(metric.value for metric in app.metric if metric.label == "Billable to clients")

        app_path = str(Path(__file__).resolve().parents[1] / "app.py")
        with (
            patch("core.config.load_config", return_value=config),
            patch("core.extract.read_pdf_pages", side_effect=read_pages) as read,
            patch("core.extract.save_pdf_extraction", side_effect=lambda data, name, pages, _: (
                save_pdf_extraction(data, name, pages, self.data_dir)
            )),
            patch("core.ap_export.load_ap", side_effect=load_ap),
        ):
            app = AppTest.from_file(app_path).run()
            self.assertFalse(app.exception)
            self.assertEqual(billable(app), "$600.00")
            self.assertIn("DA-BUNDLE", app.session_state["ap_export"]["invoices"])
            self.assertEqual(app.multiselect(key="invoice_months").value, ["2026-06", "2026-07", "2026-08"])

            late_notices = (notice_header + "BAR1,2026-06-27,2026-07-10\n").encode()
            upload(app, "notice_upload", [("late.csv", late_notices, "text/csv")])
            self.assertEqual(billable(app), "$0.00")
            upload(app, "notice_upload", [("invalid.csv", b"missing,headers", "text/csv")])
            self.assertEqual(billable(app), "$0.00")
            self.assertTrue(app.error)

            upload(app, "ap_export_upload", [("replacement.xlsx", b"replacement workbook", "application/octet-stream")])
            self.assertEqual(list(app.session_state["ap_export"]["invoices"]), ["DA-AP-ONLY"])
            upload(app, "invoice_uploads", [("new.pdf", b"new invoice", "application/pdf")])
            next(button for button in app.button if button.label == "Add invoices").click().run()
            self.assertEqual(len(app.session_state["invoice_reviews"]), 2)
            self.assertIn("2026-09", app.multiselect(key="invoice_months").value)

            def listed_pdfs():
                manager = next(panel for panel in app.sidebar.expander if panel.label == "View invoices (add/remove)")
                self.assertFalse(manager.get("file_uploader"))
                self.assertNotIn("Add invoices", [button.label for button in manager.button])
                return manager.dataframe[0].value["PDF"].tolist() if manager.dataframe else []

            self.assertEqual(listed_pdfs(), ["bundled.pdf", "new.pdf"])

            def remove_pdfs(*filenames):
                editor = next(table for table in app.sidebar.dataframe if table.key and table.key.startswith("invoice_removal_"))
                self.assertTrue(app.sidebar.button(key="remove_invoices").proto.disabled)
                app.session_state[editor.key] = {
                    "edited_rows": {index: {"Remove": True} for index, name in enumerate(listed_pdfs()) if name in filenames},
                    "added_rows": [], "deleted_rows": [],
                }
                app.run()
                self.assertTrue(all(filename in listed_pdfs() for filename in filenames))
                self.assertFalse(app.sidebar.button(key="remove_invoices").proto.disabled)
                app.sidebar.button(key="remove_invoices").click().run()
                self.assertFalse(app.exception)
                self.assertTrue(all(filename not in listed_pdfs() for filename in filenames))

            remove_pdfs("new.pdf")
            self.assertEqual(listed_pdfs(), ["bundled.pdf"])
            self.assertNotIn("2026-09", app.multiselect(key="invoice_months").value)

            fresh = AppTest.from_file(app_path).run()
            self.assertFalse(fresh.exception)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(len(fresh.session_state["invoice_reviews"]), 1)
            self.assertEqual(list(fresh.session_state["ap_export"]["invoices"]), ["DA-BUNDLE"])
            self.assertEqual(billable(fresh), "$600.00")

            upload(app, "notice_upload", [])
            upload(app, "ap_export_upload", [])
            self.assertEqual(billable(app), "$600.00")
            self.assertEqual(list(app.session_state["ap_export"]["invoices"]), ["DA-BUNDLE"])
            next(button for button in app.button if button.label == "Add invoices").click().run()
            self.assertEqual(listed_pdfs(), ["bundled.pdf", "new.pdf"])
            remove_pdfs("bundled.pdf", "new.pdf")
            self.assertEqual(listed_pdfs(), [])
            self.assertTrue((invoices / "bundled.pdf").is_file())
            self.assertEqual(next(metric.value for metric in app.metric if metric.label == "Can’t check"), "$600.00")
            self.assertEqual(len(fresh.session_state["invoice_reviews"]), 1)

    def test_export_ap_problems_from_dashboard_without_invoice_pdfs(self):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
        app.session_state["ap_export"] = {
            "invoices": {
                "=1+1": {"date": date(2026, 7, 1), "total": Decimal(200), "file": None,
                         "number": "=1+1", "job": "", "description": "",
                         "entry_totals": {(1, 1): Decimal(200), (1, 2): Decimal(200)},
                         "entry_attachments": {(1, 1): {}},
                         "entry_gross_totals": {(1, 1): Decimal(180)}},
                "DS-SEP": {"date": date(2026, 9, 1), "total": Decimal(300), "file": None,
                           "number": "DS-SEP", "job": "", "description": ""},
            },
            "problems": [],
        }
        with patch("core.results_export.export_results", wraps=export_results) as write:
            app.run()
            self.assertFalse(app.exception)
            button = next(b for b in app.main.get("download_button") if b.key == "export_results")
            self.assertFalse(button.proto.disabled)
            self.assertNotIn("export_results", [b.key for b in app.sidebar.get("download_button")])
            workbook = load_workbook(BytesIO(export_results(*write.call_args.args)))
            self.assertEqual(workbook["Invoice lines"].max_row, 1)
            problems = workbook["Problems"]
            self.assertEqual(list(problems.values)[0], ("Invoice", "Problem", "What the accounts team should do"))
            self.assertEqual((problems["A2"].value, problems["A2"].data_type), ("=1+1", "s"))
            rows = list(problems.values)[1:]
            self.assertEqual([row[1].splitlines()[0] for row in rows], [
                "No AP attachment", "AP invoice entered more than once", "AP lines do not add up to InvTotal",
            ])
            self.assertIn("1 / 1", rows[0][1])
            self.assertIn("attach it to the AP entry", rows[0][2])
            app.multiselect(key="invoice_months").set_value(["2026-09"]).run()
            only_september = load_workbook(BytesIO(export_results(*write.call_args.args)))["Problems"]
            self.assertEqual(only_september.max_row, 2)
            self.assertEqual(only_september["A2"].value, "DS-SEP")

    def test_dashboard_opens_on_brief_months_and_can_show_later_ap_invoices(self):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
        app.session_state["ap_export"] = {
            "invoices": {
                number: {"number": number, "date": date(2026, month, 1), "total": Decimal(amount),
                         "job": "", "description": "", "file": None}
                for number, month, amount in (("DA-JUL", 7, "200"), ("DS-SEP", 9, "300"))
            },
            "problems": [],
        }
        app.run()
        months = app.multiselect(key="invoice_months")
        self.assertEqual(months.value, ["2026-06", "2026-07", "2026-08"])
        self.assertEqual(app.main.dataframe[0].value.columns.tolist(), [
            "Client job", "June 2026", "July 2026", "August 2026", "Total", "Billing rule",
        ])
        rules = app.main.dataframe[0].value["Billing rule"].tolist()
        self.assertIn("cost plus 10%", rules[0])
        self.assertIn("within 7 days of destination release", rules[1])
        self.assertIn("$4.655–$5.145/gal, 40,000-ton cap", rules[1])
        self.assertEqual(rules[2], "Lump sum. No pass-through charges.")
        contract_rules = next(panel for panel in app.sidebar.expander if panel.label == "Contract rules")
        self.assertFalse(contract_rules.proto.expanded)
        freight, fuel, idle = [table.value for table in contract_rules.dataframe]
        self.assertEqual(freight["USD/ton"].tolist(), ["18.40", "19.85", "16.65", "12.90"])
        self.assertEqual(fuel["Gal/ton"].tolist(), ["1.75", "1.40"])
        self.assertEqual(idle[["Free days", "USD/day"]].values.tolist(), [[8, "300.00"], [0, "400.00"]])
        self.assertTrue(any("24-hour blocks" in caption.value for caption in contract_rules.caption))
        billed = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(billed["Total Pelican billed"], "$200.00")
        self.assertEqual(billed["Can’t check"], "$200.00")

        months.set_value([]).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.multiselect(key="invoice_months").value, [])
        billed = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(billed["Total Pelican billed"], "$500.00")
        self.assertEqual(billed["Can’t check"], "$500.00")

    def test_lump_sum_job_keeps_vendor_charges_and_bills_client_zero(self):
        text = (
            "Type: Storage\nNumber: DS-TENSAS\nDate: 07/05/26\nContract No.: 51233\n"
            "BAR1 07/03/2026 07:00 07/04/2026 07:00 1 $400.00 $400.00\nTotal: $400.00"
        )
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
        app.session_state["invoice_reviews"] = {
            ("tensas.pdf", "test"): {
                "invoice_type": STORAGE_TYPE, "invoice": parse_storage(text),
                "extraction": {"filename": "tensas.pdf", "run_name": "test", "source_path": "tensas.pdf",
                               "pages": [{"text": text}]},
            }
        }
        app.run()
        self.assertEqual(app.main.radio(key="review_section").value, "Dashboard")
        self.assertNotIn("review_section", [radio.key for radio in app.sidebar.radio])
        grid = app.main.dataframe[0]
        tensas = grid.value.loc[grid.value["Client job"] == "Tensas · 3120.001"].iloc[0]
        self.assertEqual((tensas["July 2026"], tensas["Total"]), ("$0.00", "$0.00"))
        self.assertIn("Select an amount marked ›", " ".join(caption.value for caption in app.caption))
        styler = grid.proto.arrow_data.styler
        self.assertFalse(styler.styles)
        self.assertIn("$0.00 ›".encode(), styler.display_values)
        self.assertEqual(next(metric.value for metric in app.metric if metric.label == "Total Pelican billed"), "$400.00")

        states = app._tree.get_widget_states()
        selection = states.widgets.add()
        selection.id = grid.proto.id
        selection.string_value = json.dumps({"selection": {"cells": [[2, "July 2026"]]}})
        app._run(states)
        self.assertFalse(app.exception)
        self.assertEqual(app.radio(key="review_section").value, "Client billing")
        self.assertEqual(app.selectbox(key="client_breakdown_picker").value, (2, "July 2026"))
        self.assertEqual(next(metric.value for metric in app.metric if metric.label == "Total to bill client"), "$0.00")
        self.assertIn("Tensas · Job 3120.001 · Contract 51233", [caption.value for caption in app.caption])
        self.assertIn("Lump sum. No pass-through charges.", [caption.value for caption in app.caption])
        headings = [heading.value for heading in app.main.subheader]
        self.assertIn("Client billing", headings)
        self.assertNotIn("View invoices (add/remove)", headings)
        self.assertIn("View invoices (add/remove)", [panel.label for panel in app.sidebar.expander])
        app.radio(key="review_section").set_value("Dashboard").run()
        app.selectbox(key="client_breakdown_picker").set_value((2, "Total")).run()
        app.button(key="open_client_amount").click().run()
        self.assertEqual(app.radio(key="review_section").value, "Client billing")
        self.assertIsNone(app.session_state["client_billing_month"])

    def test_demurrage_overlap_uses_storage_from_outside_the_selected_invoice_month(self):
        storage = (
            "Type: Storage\nNumber: DS-OVERLAP\nDate: 06/23/26\nContract No.: 51207\n"
            "BAR1 06/19/2026 12:00 06/22/2026 12:00 3 $400.00 $1,200.00\nTotal: $1,200.00"
        )
        demurrage = (
            "Type: All Purpose Demurrage\nNumber: DA-TRIP\nDate: 07/05/26\nContract No.: 51207\n"
            "BAR2 Riverbend 06/07 07:00 06/10 07:00 06/20 07:00 06/25 07:00 3 5 8 8 0 $300.00 $0.00\n"
            "BAR1 Riverbend 06/07 07:00 06/10 07:00 06/20 07:00 06/27 07:00 3 7 10 8 2 $300.00 $600.00\n"
            "Total: $600.00"
        )
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
        app.session_state["invoice_reviews"] = {
            (filename, filename): {
                "invoice_type": kind, "invoice": invoice,
                "extraction": {"filename": filename, "run_name": filename, "source_path": filename,
                               "pages": [{"text": text}]},
            }
            for filename, kind, invoice, text in (
                ("storage.pdf", STORAGE_TYPE, parse_storage(storage), storage),
                ("demurrage.pdf", DEMURRAGE_TYPE, parse_demurrage(demurrage), demurrage),
            )
        }
        app.run()
        app.multiselect(key="invoice_months").set_value(["2026-07"])
        app.main.radio(key="review_section").set_value("Disputes").run()
        self.assertFalse(app.exception)
        self.assertTrue(app.toggle(key="show_dispute_details").value)
        disputes, = review_tables(app)
        self.assertEqual(app.multiselect(key="invoice_months").value, ["2026-07"])
        self.assertNotIn("Dashboard totals", [panel.label for panel in app.expander])
        self.assertEqual([metric.label for metric in app.main.metric[:4]], [
            "Total Pelican billed", "To dispute", "Can’t check", "Billable to clients",
        ])
        self.assertEqual(disputes.value["Invoice number"].tolist(), ["DA-TRIP"])
        self.assertEqual(disputes.value["Owed"].tolist(), ["$0.00"])
        self.assertEqual(disputes.value["Dispute amount"].tolist(), ["$600.00"])
        self.assertIn("53 hours before Fleet Out", disputes.value["Reason"].iloc[0])
        self.assertIn("DS-OVERLAP (storage.pdf)", disputes.value["Reason"].iloc[0])
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["To dispute"], "$600.00")
        self.assertEqual(metrics["Billable to clients"], "$0.00")
        app.multiselect(key="invoice_months").set_value([]).run()
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual(metrics["Billable to clients"], "$1,320.00")
        app.main.radio(key="review_section").set_value("Client billing").run()
        self.assertFalse(app.toggle(key="show_dispute_details").value)

        app.main.radio(key="review_section").set_value("Invoices").run()
        overview, = review_tables(app)
        states = app._tree.get_widget_states()
        queue_review_click(states, overview, 0)
        app._run(states)
        charges, = [table.value for table in app.dataframe if "Barge" in table.value.columns and "Reason" in table.value.columns]
        self.assertEqual(charges["Barge"].tolist(), ["BAR1", "BAR2"])
        self.assertEqual(charges["Status"].tolist(), ["Dispute", "Accept"])
        self.assertEqual(charges["Dispute"].tolist(), ["$600.00", "$0.00"])
        self.assertIn("53 hours before Fleet Out", charges["Reason"].iloc[0])
        self.assertEqual(charges["Reason"].iloc[1], "0 billable days at $300.00/day.")
        metrics = {metric.label: metric.value for metric in app.metric}
        self.assertEqual((metrics["Billed"], metrics["Owed"], metrics["Dispute"]), ("$600.00", "$0.00", "$600.00"))
        calculation, = [panel for panel in app.expander if panel.label.startswith("Demurrage calculation")]
        self.assertFalse(calculation.proto.expanded)
        self.assertFalse(app.exception)

    def test_upload_validation_keeps_first_invoice_and_reports_each_file(self):
        storage = (
            "Type: Storage\nNumber: DS-TEST\nDate: 07/05/26\nContract No.: 51207\n"
            "BAR1 07/03/2026 07:00 07/04/2026 07:00 1 $400.00 $400.00\n"
            "Total: $400.00"
        )
        text_by_content = {
            b"first": storage,
            b"rescan": storage.replace("$400.00", "$450.00"),
            b"no-number": storage.replace("Number: DS-TEST\n", ""),
            b"missing-fields": "Type: Storage\nNumber: DS-MISSING",
            b"bad-sum": storage.replace("DS-TEST", "DS-BAD-SUM").replace("BAR1", "BAR2").replace("Total: $400.00", "Total: $450.00"),
        }
        uploads = {
            "first.pdf": b"first", "renamed.pdf": b"first", "rescan.pdf": b"rescan",
            "invalid.pdf": b"invalid", "blank.pdf": b"blank", "no-number.pdf": b"no-number",
            "missing-fields.pdf": b"missing-fields", "bad-sum.pdf": b"bad-sum",
        }

        def read_pages(content):
            if content == b"invalid":
                raise PDFReadError()
            if content == b"blank":
                raise PDFTextError("OCR returned no text.")
            return [{"page": 1, "method": "text", "text": text_by_content[content]}]

        with (
            TemporaryDirectory() as output,
            patch("core.extract.read_pdf_pages", side_effect=read_pages) as read,
            patch("core.extract.save_pdf_extraction",
                  side_effect=lambda data, name, pages, _: save_pdf_extraction(data, name, pages, output)),
        ):
            app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py")).run()
            next(picker for picker in app.sidebar.get("file_uploader") if picker.key == "invoice_uploads").set_value([
                (name, data, "application/pdf") for name, data in uploads.items()
            ]).run()
            next(button for button in app.button if button.label == "Add invoices").click().run()
            app.multiselect(key="invoice_months").set_value([])
            app.main.radio(key="review_section").set_value("Invoices").run()
            self.assertFalse(app.exception)
            batch = next(table for table in app.sidebar.dataframe if "Message" in table.value.columns)
            invoices, = review_tables(app)
            self.assertEqual(batch.value["Status"].tolist(), [
                "Accepted", "Skipped", "Needs review", "Rejected", "Rejected", "Rejected",
                "Needs review", "Needs review",
            ])
            self.assertEqual(batch.value["Message"].tolist(), [
                "Added.", "Already uploaded.", "Differs from the earlier upload. Kept first.pdf.",
                "Not a readable PDF.", "Could not read any text. OCR returned no text.",
                "No invoice number found.", "Missing date. Missing contract number. Missing printed total.",
                "Lines and total differ.",
            ])
            self.assertEqual(read.call_count, 7)
            self.assertIn("3 need review in the latest batch.", [warning.value for warning in app.sidebar.warning])
            self.assertEqual(invoices.value["PDF"].tolist(), ["first.pdf", "missing-fields.pdf", "bad-sum.pdf"])
            self.assertEqual(invoices.value["Status"].tolist(), ["Matches contract", "Needs review", "Needs review"])
            self.assertEqual(len(list(Path(output).iterdir())), 3)
            app.toggle(key="show_dispute_details").set_value(True).run()
            self.assertEqual(app.main.radio(key="review_section").value, "Disputes")
            disputes, = review_tables(app)
            self.assertEqual(disputes.value["Status"].tolist(), ["Needs review", "Needs review"])
            self.assertIn("Missing date.", disputes.value["Reason"].iloc[0])
            app.toggle(key="show_dispute_details").set_value(False).run()
            self.assertEqual(app.main.radio(key="review_section").value, "Dashboard")
            app.session_state["ap_export"] = {
                "invoices": {"DS-TEST": {
                    "number": "DS-TEST", "date": date(2026, 7, 5), "total": Decimal("400"),
                    "job": load_config()["jobs"]["51207"]["job"], "description": "",
                    "file": "renamed.pdf", "entry_attachments": {(1, 1): {"A": "renamed.pdf"}},
                }},
                "problems": [],
            }
            app.radio(key="review_section").set_value("AP Problems").run()
            missing, = review_tables(app)
            self.assertEqual(missing.value["Invoice number"].tolist(), ["DS-MISSING", "DS-BAD-SUM"])
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertEqual(metrics["PDFs missing from AP · Missing"], "2")
            self.assertIn("Printed PDF total · $450.00", [caption.value for caption in app.caption])
            self.assertIn("1 with missing or conflicting totals excluded from the amount.", [
                caption.value for caption in app.caption
            ])

    def test_fuel_escalator_has_its_own_table(self):
        text = (
            "Type: Freight\nNumber: FR-TEST\nDate: 07/05/26\nContract No.: 51207\n"
            "Origin: Riverbend Quarry Dest.: Gulf Terminal Dock\n"
            "BAR1 06/11/2026 06/15/2026 $18.40 1500.00 1500.00 $27,600.00\n"
            "BAR1 06/11/2026 Escalator $3.70 1500.00 1500.00 $5,550.00\n"
            "BAR2 06/12/2026 06/16/2026 $18.40 1500.00 1500.00 $27,600.00\n"
            "BAR2 06/12/2026 Escalator $3.70 1500.00 1500.00 $5,550.00\n"
            "Total: 3000.00 $66,300.00"
        )
        config = load_config()
        route = next(r for r in config["freight"]["routes"] if (r["origin"], r["dest"]) == ("riverbend", "gulf_terminal"))
        route["rate_per_ton"] = "18.39"
        with (
            patch("core.eia.load_index", return_value={"2026-06": "4.606"}),
            patch("core.config.load_config", return_value=config),
        ):
            app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
            app.session_state["invoice_reviews"] = {
                ("freight.pdf", "test"): {
                    "invoice_type": FREIGHT_TYPE,
                    "invoice": parse_freight(text),
                    "extraction": {
                        "filename": "freight.pdf", "run_name": "test",
                        "source_path": "freight.pdf", "pages": [{"text": text}],
                    },
                },
            }
            app.run()
            self.assertEqual(app.main.radio(key="review_section").options, [
                "Dashboard", "Disputes", "Client billing", "AP Problems", "Invoices", "Barges",
            ])
            app.main.radio(key="review_section").set_value("Invoices").run()
            self.assertEqual(app.radio(key="invoice_charge_type").value, "All charges")
            breakdown, = [panel for panel in app.expander if panel.label == "Charge breakdown"]
            self.assertFalse(breakdown.proto.expanded)
            self.assertEqual(len(breakdown.metric), 14)
            self.assertEqual([metric.label for metric in app.main.metric[:4]], [
                "Total Pelican billed", "To dispute", "Can’t check", "Billable to clients",
            ])
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertIn("Owed per contract", metrics)
            self.assertNotIn("Total difference · AP − calculated", metrics)
            self.assertEqual(app.toggle(key="show_dispute_details").label, "Review disputes")
            app.radio(key="invoice_charge_type").set_value(FREIGHT_TYPE).run()
            freight, = review_tables(app)
            self.assertEqual(freight.value["Printed base freight total"].tolist(), ["$55,200.00"])
            self.assertNotIn("Printed fuel escalator total", freight.value)

            app.radio(key="invoice_charge_type").set_value("Fuel Escalator").run()
            fuel, = review_tables(app)
            self.assertEqual(fuel.value["Printed fuel escalator total"].tolist(), ["$11,100.00"])
            self.assertNotIn("Printed base freight total", fuel.value)
            page = SimpleNamespace(page_number=1, extract_text_lines=lambda **_: [
                {"text": line, "x0": 30, "top": 50 + i * 20, "x1": 250, "bottom": 60 + i * 20}
                for i, line in enumerate(text.splitlines()[-5:-1])
            ])
            for kind, expected in (
                ("Fuel Escalator", [(30, 70, 250, 80), (30, 110, 250, 120)]),
                (FREIGHT_TYPE, [(30, 50, 250, 60), (30, 90, 250, 100)]),
            ):
                app.radio(key="invoice_charge_type").set_value(kind).run()
                grid, = review_tables(app)
                states = app._tree.get_widget_states()
                queue_review_click(states, grid, 0)
                with (
                    patch("pdfplumber.open") as source,
                    patch("core.pdf_preview.render_pdf_page", return_value=Image.new("RGB", (20, 20))) as render,
                ):
                    source.return_value.__enter__.return_value.pages = [page]
                    app._run(states)
                    render.assert_not_called()
                    self.assertFalse(app.get("image"))
                    click_pdf_preview(app, review_tables(app)[0], 0)
                    render.assert_called_once_with(page, expected)
                self.assertFalse(app.exception)
                self.assertTrue(app.get("image"))
                self.assertNotIn("Review an issue", [radio.label for radio in app.radio])
                self.assertTrue(any("BAR1" in error.value and "BAR2" in error.value for error in app.error))

            app.session_state["ap_export"] = {
                "invoices": {
                    "FR-TEST": {
                        "number": "FR-TEST", "date": date(2026, 6, 30), "total": Decimal("66300"),
                        "job": config["jobs"]["51207"]["job"], "description": "", "file": "freight.pdf",
                    },
                },
                "problems": [],
            }
            app.run()
            app.radio(key="invoice_charge_type").set_value("Fuel Escalator").run()
            app.multiselect(key="invoice_months").set_value(["2026-07"]).run()
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertEqual(metrics["Total billed · uploaded PDFs"], "$66,300.00")
            self.assertEqual(metrics["Total Pelican billed"], "$66,300.00")
            fuel, = review_tables(app)
            self.assertEqual(fuel.value["Contract fuel escalator"].tolist(), ["$11,070.00"])
            with (
                patch("core.eia.load_index", return_value={"2026-06": "4.600"}),
                patch("core.results_export.export_results", wraps=export_results) as write,
            ):
                app.toggle(key="show_dispute_details").set_value(True).run()
                details, = review_tables(app)
                workbook = load_workbook(BytesIO(export_results(*write.call_args.args)))
                exported_reason = workbook["Invoice lines"]["G3"].value
                self.assertEqual(details.value["Reason"].iloc[0], exported_reason)
                self.assertIn("Printed fuel escalator rate $3.70/ton. Contract rate $3.68/ton", exported_reason)
                self.assertIn("2026-06 EIA index of $4.600/gal and Riverbend Quarry's 1.75 gal/ton factor", exported_reason)
            self.assertEqual(details.value["Charge type"].tolist(), ["Fuel Escalator", "Freight"])
            self.assertEqual(details.value["Dispute amount"].tolist(), ["$60.00", "$30.00"])
            self.assertEqual(details.value["Status"].tolist(), ["Dispute", "Dispute"])
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertEqual(metrics["Dispute table total"], "$90.00")
            self.assertEqual(metrics["Dispute table total"], metrics["To dispute"])
            self.assertIn("1 invoice", [caption.value for caption in app.caption])

            states = app._tree.get_widget_states()
            queue_review_click(states, details, 0)
            with (
                patch("pdfplumber.open") as document,
                patch("core.pdf_preview.render_pdf_page", return_value=Image.new("RGB", (20, 20))) as render,
            ):
                document.return_value.__enter__.return_value.pages = [page]
                app._run(states)
                self.assertNotIn("#### Contract check", [item.value for item in app.markdown])
                click_pdf_preview(app, review_tables(app)[0], 0)
                checks = [item.value.replace("\\$", "$") for item in app.markdown]
                self.assertIn("#### Contract check", checks)
                self.assertTrue(any("($4.606 − $2.50) × 1.75 = $3.69/ton" in check for check in checks))
                self.assertTrue(any("The invoice shows $3.70/ton" in check for check in checks))
                render.assert_called_once_with(page, [
                    (30, 50, 250, 60), (30, 90, 250, 100), (30, 70, 250, 80), (30, 110, 250, 120),
                ])

            app.toggle(key="show_dispute_details").set_value(False).run()
            app.radio(key="review_section").set_value("AP Problems").run()
            self.assertEqual(len(app.radio), 1)
            problems, = review_tables(app)
            self.assertEqual(problems.value["Problem"].tolist(), ["AP invoice date differs from PDF"])

            app.multiselect(key="invoice_months").set_value(["2026-06"]).run()
            self.assertFalse(app.exception)
            self.assertFalse(review_tables(app))
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertEqual(metrics["Total billed · uploaded PDFs"], "—")
            self.assertEqual(metrics["Total Pelican billed"], "—")
            self.assertEqual(metrics["Can’t check"], "$0.00")
            self.assertEqual(metrics["Owed per contract"], "—")
            self.assertEqual(app.session_state["freight_by_barge"], {})
            app.multiselect(key="invoice_months").set_value([]).run()
            self.assertEqual(len(review_tables(app)), 1)

            storage_text = (
                "Type: Storage\nNumber: DS-TEST\nDate: 09/04/26\nContract No.: 51207\n"
                "BAR1 08/30/2026 07:00 08/31/2026 07:00 1 $400.00 $400.00\n"
                "Total: $400.00"
            )
            app.session_state["invoice_reviews"][("storage.pdf", "storage")] = {
                "invoice_type": STORAGE_TYPE,
                "invoice": parse_storage(storage_text),
                "extraction": {
                    "filename": "storage.pdf", "run_name": "storage",
                    "source_path": "storage.pdf", "pages": [{"text": storage_text}],
                },
            }
            app.session_state["ap_export"]["invoices"]["DS-TEST"] = {
                "number": "DS-TEST", "date": date(2026, 9, 4), "total": Decimal("390"),
                "entry_totals": {(1, 1): Decimal("390"), (1, 2): Decimal("390")},
                "job": config["jobs"]["51207"]["job"], "description": "", "file": "storage.pdf",
            }
            app.session_state["ap_export"]["invoices"]["DA-AUG"] = {
                "number": "DA-AUG", "date": date(2026, 8, 1), "total": Decimal("600"),
                "job": config["jobs"]["51207"]["job"], "description": "", "file": None,
            }
            app.run()
            app.radio(key="review_section").set_value("Invoices").run()
            self.assertEqual(app.radio(key="invoice_charge_type").value, "Fuel Escalator")
            app.multiselect(key="invoice_months").set_value(["2026-07", "2026-09"])
            app.radio(key="invoice_charge_type").set_value("All charges").run()
            invoices, = review_tables(app)
            self.assertEqual(invoices.value.columns.tolist(), [
                "Action", "Invoice number", "Invoice date", "Billed total", "Owed", "Dispute", "Status", "PDF",
            ])
            self.assertEqual(invoices.value["Action"].tolist(), ["Review", "Review"])
            self.assertIn("Action", invoices.proto.button_click_widgets)
            self.assertEqual(json.loads(invoices.proto.columns)["Action"]["width"], 64)
            self.assertEqual(invoices.value["Invoice number"].tolist(), ["FR-TEST", "DS-TEST"])
            self.assertEqual(invoices.value["Billed total"].tolist(), ["$66,300.00", "$400.00"])
            self.assertEqual(invoices.value["Owed"].tolist(), ["$66,240.00", "$400.00"])
            self.assertEqual(invoices.value["Dispute"].tolist(), ["$60.00", "$0.00"])
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertEqual(metrics["Total billed · uploaded PDFs"], "$66,700.00")
            self.assertEqual(metrics["Owed per contract"], "$66,640.00")
            self.assertNotIn("AP InvTotal · compared", metrics)

            states = app._tree.get_widget_states()
            queue_review_click(states, invoices, 0)
            with (
                patch("pdfplumber.open") as source,
                patch("core.pdf_preview.render_pdf_page", return_value=Image.new("RGB", (20, 20))) as render,
            ):
                source.return_value.__enter__.return_value.pages = [page]
                app._run(states)
                render.assert_not_called()
                click_pdf_preview(app, review_tables(app)[0], 0)
                render.assert_called_once_with(page, [(30, 50, 250, 60), (30, 90, 250, 100),
                                                      (30, 70, 250, 80), (30, 110, 250, 120)])

            app.radio(key="review_section").set_value("Barges").run()
            self.assertEqual(len(app.radio), 1)
            barges, = review_tables(app)
            self.assertEqual(barges.value["Barge"].tolist(), ["BAR1", "BAR2"])
            self.assertEqual(barges.value["Contract number"].tolist(), ["51207", "51207"])
            self.assertEqual(barges.value["Storage billed"].tolist(), ["$400.00", "—"])
            self.assertEqual(barges.value["Fuel Escalator billed"].tolist(), ["$5,550.00", "$5,550.00"])

            states = app._tree.get_widget_states()
            queue_review_click(states, barges, 0)
            app._run(states)
            self.assertTrue(app.get("dialog"))
            details = next(table.value for table in app.dataframe if "Matching invoices" in table.value)
            self.assertEqual(details["Contract number"].unique().tolist(), ["51207"])
            self.assertEqual(
                app.selectbox(key="barge_source_BAR1").options,
                ["DS-TEST · storage.pdf", "FR-TEST · freight.pdf"],
            )

            app.selectbox(key="barge_source_BAR1").set_value("test")
            states = app._tree.get_widget_states()
            queue_review_click(states, review_tables(app)[0], 0)
            with (
                patch("pdfplumber.open") as source,
                patch("core.pdf_preview.render_pdf_page", return_value=Image.new("RGB", (20, 20))) as render,
            ):
                source.return_value.__enter__.return_value.pages = [page]
                app._run(states)
                source.assert_not_called()
                click_pdf_preview(app, review_tables(app)[0], 0)
                source.assert_called_once_with("freight.pdf")
                render.assert_called_once_with(page, [(30, 50, 250, 60), (30, 70, 250, 80)])

            app.multiselect(key="invoice_months").set_value(["2026-09"]).run()
            barges, = review_tables(app)
            self.assertEqual(barges.value["Barge"].tolist(), ["BAR1"])
            self.assertEqual(barges.value["Freight billed"].tolist(), ["—"])

            app.session_state["ap_export"]["invoices"]["DS-TEST"]["entry_totals"][(1, 2)] = Decimal("395")
            with patch("core.eia.load_index", return_value={}):
                app.multiselect(key="invoice_months").set_value(["2026-07", "2026-09"])
                app.radio(key="review_section").set_value("AP Problems").run()
            comparison = next(table.value for table in app.main.dataframe if "AP InvTotal − calculated" in table.value)
            self.assertEqual(comparison["AP InvTotal"].tolist(), ["Conflicting totals", "$66,300.00"])
            self.assertEqual(comparison["AP InvTotal − calculated"].tolist(), ["—", "—"])
            self.assertFalse(any(metric.label == "AP InvTotal · compared" for metric in app.metric))

            app.session_state["ap_export"]["invoices"]["DS-MISSING"] = {
                "number": "DS-MISSING", "date": date(2026, 7, 5), "total": Decimal("400"),
                "job": "", "description": "", "file": None, "entry_attachments": {(2, 6131): {}},
            }
            app.session_state["ap_export"]["invoices"]["FR-TEST"]["total"] = Decimal("0")
            app.multiselect(key="invoice_months").set_value(["2026-07"])
            app.radio(key="review_section").set_value("AP Problems").run()
            missing, discrepancies = review_tables(app)
            expected_columns = ["Invoice number", "PDF or AP attachment", "Problem", "Details", "Action"]
            self.assertEqual(missing.value.columns.tolist(), expected_columns)
            self.assertEqual(discrepancies.value.columns.tolist(), expected_columns)
            self.assertEqual(missing.value["Problem"].tolist(), ["No AP attachment"])
            self.assertEqual(missing.value["Details"].tolist(), ["AP entry: 2 / 6131 | AP total: $400.00"])
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertEqual(metrics["Missing PDFs · Can't check"], "1")
            self.assertIn("AP InvTotal · $400.00", [caption.value for caption in app.caption])
            self.assertIn("Pelican", missing.value.iloc[0]["Action"])
            self.assertEqual(discrepancies.value["Problem"].tolist(), [
                "AP invoice date differs from PDF", "AP invoice total differs from PDF",
            ])
            self.assertEqual(discrepancies.value["Details"].tolist(), [
                "AP date: 2026-06-30 | PDF date: 2026-07-05", "AP total: $0.00 | PDF total: $66,300.00",
            ])
            self.assertEqual(discrepancies.value["Action"].tolist(), [
                "Correct the AP date to match the invoice.", "Verify the printed total and correct the AP entry.",
            ])

            duplicate = app.session_state["ap_export"]["invoices"]["DS-MISSING"]
            duplicate["entry_totals"] = {(2, 6131): Decimal("400"), (2, 6132): Decimal("400")}
            duplicate["entry_attachments"][(2, 6132)] = {}
            app.run()
            _, entered_twice, _ = review_tables(app)
            self.assertEqual(entered_twice.value["Invoice number"].tolist(), ["DS-MISSING"])
            self.assertEqual(entered_twice.value["Details"].tolist(), [
                "Entries: 2 | AP entries and totals: 2 / 6131 ($400.00), 2 / 6132 ($400.00)",
            ])
            self.assertEqual(
                next(metric.value for metric in app.metric if metric.label == "Missing PDFs · Can't check"), "1"
            )
            self.assertIn("AP InvTotal · $400.00", [caption.value for caption in app.caption])

            app.multiselect(key="invoice_months").set_value(["2026-07", "2026-09"])
            app.radio(key="review_section").set_value("Client billing").run()
            billable, = review_tables(app)
            self.assertEqual(billable.value["Invoice month"].tolist(), ["July 2026", "September 2026"])
            self.assertEqual(billable.value["Charge type"].tolist(), ["Fuel Escalator", "Storage"])
            self.assertEqual(billable.value["Client total"].tolist(), ["$12,177.00", "$440.00"])
            self.assertIn("Sabine Pass · Job 3108.002 · Contract 51207", [caption.value for caption in app.caption])
            total = next(metric for metric in app.metric if metric.label == "Total to bill client")
            self.assertEqual(total.value, "$12,617.00")
            metrics = {metric.label: metric.value for metric in app.metric}
            self.assertEqual(metrics["Billable to clients"], total.value)
            grid = app.main.dataframe[0].value
            self.assertEqual(grid.columns.tolist(), ["Client job", "July 2026", "September 2026", "Total", "Billing rule"])
            self.assertEqual(grid["Client job"].tolist(), [
                "Sabine Pass · 3108.002", "Ascension · 3115.006", "Tensas · 3120.001", "Total",
            ])
            self.assertEqual(grid["Total"].tolist(), [total.value, "—", "$0.00", total.value])
            self.assertEqual(grid.iloc[-1][["July 2026", "September 2026"]].tolist(), ["$12,177.00", "$440.00"])
            self.assertEqual(metrics["Total Pelican billed"], "$67,100.00")
            self.assertEqual(metrics["Can’t check"], "$400.00")
            self.assertIn("2 from PDFs + 1 from AP, after credits", [caption.value for caption in app.caption])

            app.button(key="view_billed_invoices").click().run()
            self.assertEqual(app.radio(key="review_section").value, "Invoices")
            self.assertEqual(app.radio(key="invoice_charge_type").value, "Billed sources")
            self.assertEqual(app.multiselect(key="invoice_months").value, ["2026-07", "2026-09"])
            source_rows, = review_tables(app)
            self.assertEqual(source_rows.value["Billed amount"].tolist(), ["$66,300.00", "$400.00", "$400.00"])
            self.assertEqual(source_rows.value["Source"].tolist(), ["Invoice PDF", "Invoice PDF", "AP only"])
            app.radio(key="invoice_charge_type").set_value("All charges").run()
            invoices, = review_tables(app)
            self.assertEqual(set(invoices.value["Invoice number"]), {"FR-TEST", "DS-TEST"})
            app.radio(key="review_section").set_value("Dashboard").run()
            app.button(key="view_ap_only_invoices").click().run()
            source_rows, = review_tables(app)
            self.assertEqual(source_rows.value["Invoice number"].tolist(), ["DS-MISSING"])
            self.assertEqual(source_rows.value["Status"].tolist(), ["Can’t check"])
            app.radio(key="review_section").set_value("AP Problems").run()
            app.button(key="view_client_breakdown").click().run()
            self.assertEqual(app.radio(key="review_section").value, "Client billing")
            self.assertEqual(app.multiselect(key="invoice_months").value, ["2026-07", "2026-09"])
            combined_billing, = review_tables(app)
            self.assertIn("Markup rate", combined_billing.value.columns)
            self.assertEqual(combined_billing.value["Contract"].tolist(), ["Sabine Pass · 51207", "Sabine Pass · 51207"])

            states = app._tree.get_widget_states()
            selection = states.widgets.add()
            selection.id = app.main.dataframe[0].proto.id
            selection.string_value = json.dumps({"selection": {"cells": [[0, "July 2026"]]}})
            app._run(states)
            self.assertEqual(app.selectbox(key="client_breakdown_picker").value, (0, "July 2026"))
            billable, = review_tables(app)
            self.assertEqual(billable.value["Invoice month"].tolist(), ["July 2026"])
            self.assertEqual(billable.value["Client total"].tolist(), ["$12,177.00"])
            self.assertEqual(billable.value["Contract"].tolist(), ["Sabine Pass · 51207"])
            self.assertNotIn("Markup rate", billable.value.columns)
            self.assertIn("Markup rate · 10.00%", [caption.value for caption in app.caption])
            self.assertEqual(app.multiselect(key="invoice_months").value, ["2026-07", "2026-09"])

            states = app._tree.get_widget_states()
            queue_review_click(states, billable, 0)
            app._run(states)
            self.assertFalse(any(select.label == "Source PDF" for select in app.selectbox))
            with (
                patch("pdfplumber.open") as document,
                patch("core.pdf_preview.render_pdf_page", return_value=Image.new("RGB", (20, 20))) as render,
            ):
                document.return_value.__enter__.return_value.pages = [page]
                document.assert_not_called()
                click_pdf_preview(app, review_tables(app)[0], 0)
                document.assert_called_once_with("freight.pdf")
                render.assert_called_once_with(page, [(30, 70, 250, 80), (30, 110, 250, 120)])

            app.multiselect(key="invoice_months").set_value(["2026-09"]).run()
            self.assertEqual(next(metric.value for metric in app.metric if metric.label == "Total to bill client"), "$440.00")
            self.assertEqual(app.main.dataframe[0].value.columns.tolist(), ["Client job", "September 2026", "Total", "Billing rule"])
            app.multiselect(key="invoice_months").set_value(["2026-06"]).run()
            self.assertEqual(app.main.dataframe[0].value["June 2026"].tolist(), ["—", "—", "$0.00", "—"])

    def test_matching_invoice_opens_from_table_with_unhighlighted_preview(self):
        text = (
            "Type: Storage\nNumber: DS-TEST\nDate: 07/05/26\nContract No.: 51207\n"
            "BAR1 07/03/2026 07:00 07/04/2026 07:00 1 $400.00 $400.00\n"
            "Total: $400.00"
        )
        config = {
            "storage": {"free_days": 0, "rate_per_day": "400"},
            "time_counting": {"day_hours": 24, "part_day_is_full": True},
            "dashboard": {"default_from": date(2026, 6, 1), "default_to": date(2026, 8, 31)},
        }
        with (
            TemporaryDirectory() as directory,
            pypdfium2.PdfDocument.new() as pdf,
            patch("core.config.load_config", return_value=config),
        ):
            path = Path(directory) / "storage.pdf"
            pdf.new_page(612, 792).close()
            pdf.save(path)
            app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
            app.session_state["invoice_reviews"] = {
                (path.name, "test"): {
                    "invoice_type": STORAGE_TYPE,
                    "invoice": parse_storage(text),
                    "extraction": {
                        "filename": path.name,
                        "run_name": "test",
                        "source_path": str(path),
                        "pages": [{"page": 1, "method": "text", "text": text}],
                    },
                },
            }
            app.run()
            app.main.radio(key="review_section").set_value("Invoices").run()
            invoices, = review_tables(app)
            self.assertEqual(invoices.value["Invoice number"].tolist(), ["DS-TEST"])
            self.assertEqual(len(app.main.metric), 18)
            app.radio(key="invoice_charge_type").set_value(STORAGE_TYPE).run()
            self.assertEqual(len(review_tables(app)), 1)
            self.assertEqual(len(app.main.metric), 18)
            grid = review_tables(app)[0]
            self.assertEqual(grid.value["Status"].tolist(), ["Matches contract"])
            # AppTest requires a widget event for button columns.
            states = app._tree.get_widget_states()
            queue_review_click(states, grid, 0)
            with patch("core.pdf_preview.render_pdf_page", wraps=render_pdf_page) as render:
                app._run(states)
                render.assert_not_called()
                explanations = next(table.value for table in app.dataframe if "Reason" in table.value)
                self.assertEqual(explanations["Reason"].tolist(), ["1 billable day at $400.00/day."])
                click_pdf_preview(app, review_tables(app)[0], 0)
                self.assertNotIn("#### Contract check", [item.value for item in app.markdown])
                self.assertTrue(app.get("image"))
                click_pdf_preview(app, review_tables(app)[0], 0)
                render.assert_called_once()

            self.assertFalse(app.exception)
            self.assertTrue(app.get("dialog"))
            self.assertFalse(app.get("image"))
            self.assertEqual(render.call_args.args[1], [])

            later = text.replace("DS-TEST", "DS-LATER").replace("07/05/26", "08/03/26")
            app.session_state["invoice_reviews"][("later.pdf", "later")] = {
                "invoice_type": STORAGE_TYPE,
                "invoice": parse_storage(later),
                "extraction": {
                    "filename": "later.pdf", "run_name": "later", "source_path": str(path),
                    "pages": [{"page": 1, "method": "text", "text": later}],
                },
            }
            app.run()
            app.multiselect(key="invoice_months").set_value(["2026-07"])
            app.radio(key="invoice_charge_type").set_value("All charges").run()
            invoices, = review_tables(app)
            self.assertEqual(invoices.value["Invoice number"].tolist(), ["DS-TEST"])
            self.assertEqual(invoices.value["Status"].tolist(), ["Matching charge kept"])
            self.assertEqual(invoices.value["Dispute"].tolist(), ["$0.00"])

            page = SimpleNamespace(page_number=1, extract_text_lines=lambda **_: [{
                "text": text.splitlines()[4], "x0": 30, "top": 50, "x1": 250, "bottom": 60,
            }])
            states = app._tree.get_widget_states()
            queue_review_click(states, invoices, 0)
            with (
                patch("pdfplumber.open") as source,
                patch("core.pdf_preview.render_pdf_page", return_value=Image.new("RGB", (20, 20))) as render,
            ):
                source.return_value.__enter__.return_value.pages = [page]
                app._run(states)
                render.assert_not_called()
                click_pdf_preview(app, review_tables(app)[0], 0)
                render.assert_called_once_with(page, [(30, 50, 250, 60)])
            self.assertTrue(any("DS-LATER (2026-08-03, later.pdf)" in notice.value for notice in app.info))
            self.assertFalse(any(button.label.startswith("Confirm duplicate") for button in app.button))

            app.radio(key="review_section").set_value("Barges").run()
            barges, = review_tables(app)
            self.assertEqual(barges.value["Matching charge lines"].tolist(), [1])

            reloaded = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"))
            reloaded.session_state["invoice_reviews"] = dict(reversed(app.session_state["invoice_reviews"].items()))
            reloaded.session_state["review_section"] = "Invoices"
            reloaded.run()
            metrics = {metric.label: metric.value for metric in reloaded.metric}
            self.assertEqual(metrics["Total billed · uploaded PDFs"], "$800.00")
            self.assertEqual(metrics["Owed per contract"], "$400.00")
            self.assertEqual(metrics["To dispute"], "$400.00")
            reloaded.toggle(key="show_dispute_details").set_value(True).run()
            disputes, = review_tables(reloaded)
            self.assertEqual(disputes.value["Invoice number"].tolist(), ["DS-LATER"])
            self.assertEqual(disputes.value.columns.tolist(), [
                "Action", "Invoice number", "Charge type", "PDF", "Printed charge", "Owed", "Dispute amount", "Reason", "Status",
            ])
            self.assertEqual(disputes.value["Owed"].tolist(), ["$0.00"])
            self.assertEqual(disputes.value["Dispute amount"].tolist(), ["$400.00"])
            self.assertEqual(disputes.value["Reason"].tolist(), ["BAR1 matches the charge on DS-TEST."])
            self.assertEqual(disputes.value["Status"].tolist(), ["Dispute"])

            memo = (
                "Type: Credit Memo\nNumber: CM-LATER\nDate: 09/04/26\nContract No.: 51207\n"
                "Reference invoice: DS-LATER\nBarge BAR1: trip released 07/04/2026 was billed twice.\n"
                "Credit amount: -$400.00"
            )
            reloaded.session_state["invoice_reviews"][("memo.pdf", "memo")] = {
                "invoice_type": CREDIT_MEMO_TYPE,
                "invoice": parse_credit_memo(memo),
                "extraction": {
                    "filename": "memo.pdf", "run_name": "memo", "source_path": str(path),
                    "pages": [{"page": 1, "method": "text", "text": memo}],
                },
            }
            reloaded.multiselect(key="invoice_months").set_value(["2026-07", "2026-08"])
            reloaded.radio(key="review_section").set_value("Invoices").run()
            invoices, = review_tables(reloaded)
            self.assertEqual(invoices.value["Status"].tolist(), ["Duplicate charge covered by credit memo", "Matches contract"])
            self.assertEqual(invoices.value["Billed total"].tolist(), ["$0.00", "$400.00"])
            self.assertEqual(invoices.value["Owed"].tolist(), ["$0.00", "$400.00"])
            metrics = {metric.label: metric.value for metric in reloaded.metric}
            self.assertEqual(metrics["Total billed · uploaded PDFs"], "$800.00")
            self.assertEqual(metrics["Owed per contract"], "$400.00")
            self.assertEqual(metrics["To dispute"], "$0.00")
            with patch("core.results_export.export_results", wraps=export_results) as write:
                reloaded.multiselect(key="invoice_months").set_value([]).run()
                workbook = load_workbook(BytesIO(export_results(*write.call_args.args)))
                rows = list(workbook["Invoice lines"].values)[1:]
                self.assertEqual(sum(row[3] for row in rows), 400)
                self.assertEqual(sum(row[5] for row in rows), 400)
                self.assertEqual([row for row in rows if row[0] == "CM-LATER"], [
                    ("CM-LATER", 1, "BAR1", -400, "Accept", -400, "Credits the duplicate BAR1 line on DS-LATER."),
                ])
            metrics = {metric.label: metric.value for metric in reloaded.metric}
            self.assertEqual(metrics["Total billed · uploaded PDFs"], "$400.00")
            self.assertEqual(metrics["Total Pelican billed"], "$400.00")
            reloaded.multiselect(key="invoice_months").set_value(["2026-09"]).run()
            metrics = {metric.label: metric.value for metric in reloaded.metric}
            self.assertEqual(metrics["Total billed · uploaded PDFs"], "$-400.00")
