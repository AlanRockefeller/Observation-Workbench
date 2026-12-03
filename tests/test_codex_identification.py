import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from observation_workbench.models import StudyObservation, StudyPhoto
from observation_workbench.services import codex_identification as codex
from observation_workbench.ui import codex_identification_panel
from observation_workbench.ui.codex_identification_panel import (
    CodexIdentificationDialog,
)


class CodexIdentificationTests(unittest.TestCase):
    def test_default_uses_newest_visible_image_capable_sol(self):
        def model(slug, *, visibility="list", modalities=("text", "image")):
            return {
                "slug": slug,
                "visibility": visibility,
                "input_modalities": modalities,
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                ],
                "default_reasoning_level": "low",
            }

        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, {"CODEX_HOME": home}),
        ):
            # Without the CLI catalog, leave the model and effort to the CLI.
            self.assertEqual(
                codex.default_codex_options(codex.codex_models()),
                codex.CodexRunOptions("", ""),
            )
            (Path(home) / "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": [
                            model("gpt-6.3-sol"),
                            model("gpt-6.10-sol"),
                            model("gpt-7-sol", modalities=("text",)),
                            model("gpt-8-sol", visibility="hide"),
                            model("gpt-9-astra"),
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                codex.default_codex_options(codex.codex_models()),
                codex.CodexRunOptions("gpt-6.10-sol", "medium"),
            )

    def test_followups_reuse_photo_order_and_send_prompt_with_explicit_options(self):
        photos = [
            StudyPhoto(index, f"https://example.test/{index}") for index in range(1, 4)
        ]
        observation = StudyObservation(
            42, "observer", description="Under oak", photos=photos
        )
        initial = {
            "name": "Agaricus",
            "rank": "genus",
            "evidence": "Free gills.",
            "alternatives": [],
            "missing_evidence": "Spore print.",
        }
        revised = {**initial, "evidence": "Free gills and a brown spore print."}
        responses = iter(
            [
                initial,
                {
                    "reply": "The key feature is gill attachment.",
                    "identification": None,
                },
                {"reply": "That supports Agaricus.", "identification": revised},
            ]
        )
        runs = []

        def save_photo(photo, path, *_):
            if photo is photos[0]:
                return False
            path.write_text(str(photo.photo_id), encoding="utf-8")
            return True

        def run_codex(command, folder, prompt, _):
            images = [
                Path(command[index + 1]).read_text(encoding="utf-8")
                for index, argument in enumerate(command)
                if argument == "--image"
            ]
            runs.append((command, prompt, images))
            (folder / "response.json").write_text(
                json.dumps(next(responses)), encoding="utf-8"
            )

        client, cache, cancelled = Mock(), Mock(), codex.CodexCancellation()
        sol = codex.CodexRunOptions("gpt-6.2-sol", "medium")
        astra = codex.CodexRunOptions("gpt-6.2-astra", "high")
        with (
            patch.object(codex, "_save_photo", side_effect=save_photo),
            patch.object(codex, "_run_codex", side_effect=run_codex),
        ):
            first = codex.identify_with_codex(
                "codex", observation, photos[2], client, cache, cancelled, sol
            )
            second = codex.refine_with_codex(
                "codex",
                first,
                "How can I distinguish it?",
                client,
                cache,
                cancelled,
                astra,
            )
            third = codex.refine_with_codex(
                "codex",
                second,
                "The spore print is brown.",
                client,
                cache,
                cancelled,
                sol,
            )

        self.assertEqual(second.identification, first.identification)
        self.assertEqual(third.identification.evidence, revised["evidence"])
        self.assertIn("How can I distinguish it?", third.turns[-1].prompt)
        self.assertIn(second.turns[-1].reply, third.turns[-1].prompt)
        self.assertIn("Initial identification: Agaricus (genus)", third.turns[-1].prompt)
        for turn, (command, prompt, images) in zip(third.turns, runs, strict=True):
            self.assertEqual(turn.prompt, prompt)
            self.assertIn(f"--model={turn.options.model}", command)
            self.assertIn(f'model_reasoning_effort="{turn.options.effort}"', command)
            self.assertIn("--ephemeral", command)
            self.assertEqual(images, ["3", "2"])


    def test_parse_keeps_comment_lookalikes_and_valid_zoom_requests(self):
        result = codex._parse_identification(
            {
                "name": "Amanita muscaria",
                "rank": "species",
                "evidence": "Red cap with white warts.",
                "alternatives": [],
                "missing_evidence": "",
                "id_comment": " Unlike A. persicina, the cap is deep red. ",
                "lookalike_names": ["Amanita persicina", " ", "Amanita flavoconia"],
                "zoom_requests": [
                    {"photo": 1, "left": 0.4, "top": 0.5, "width": 0.2,
                     "height": 0.1, "feature": "volva"},
                    {"photo": 2, "left": 1.5, "top": 0, "width": 0.1,
                     "height": 0.1, "feature": "off image"},
                    {"photo": "x", "left": 0, "top": 0, "width": 1,
                     "height": 1, "feature": "bad index"},
                    {"photo": 1, "left": 1e999, "top": 0, "width": -1e999,
                     "height": 1, "feature": "not finite"},
                ],
            }
        )
        self.assertEqual(
            result.apply_comment(),
            "Unlike A. persicina, the cap is deep red.\n\n(Suggested by Codex.)",
        )
        self.assertEqual(
            result.lookalike_names, ("Amanita persicina", "Amanita flavoconia")
        )
        self.assertEqual(
            result.zoom_requests,
            (codex.CodexZoomRequest(1, 0.4, 0.5, 0.2, 0.1, "volva"),),
        )
        bare = codex.CodexIdentification("Agaricus", "genus", "", (), "")
        self.assertEqual(bare.apply_comment(), "Suggested by Codex.")

    def test_crop_rectangle_pads_enforces_minimum_and_stays_in_bounds(self):
        zoom = codex.CodexZoomRequest
        self.assertEqual(
            codex.crop_rectangle(4000, 3000, zoom(1, 0.4, 0.4, 0.2, 0.2, "")),
            (1400, 1050, 1200, 900),
        )
        self.assertEqual(
            codex.crop_rectangle(4000, 3000, zoom(1, 0.95, 0.95, 0.2, 0.2, "")),
            (3250, 2250, 750, 750),
        )
        self.assertEqual(
            codex.crop_rectangle(100, 100, zoom(1, -1, -1, 3, 3, "")),
            (0, 0, 100, 100),
        )
        self.assertIsNone(
            codex.crop_rectangle(4000, 3000, zoom(1, 1.2, 0, 0.1, 0.1, ""))
        )

    def test_local_records_count_candidates_and_list_local_congeners(self):
        observation = StudyObservation(
            42, "observer", latitude=37.77, longitude=-122.42
        )
        identification = codex.CodexIdentification(
            "Amanita muscaria",
            "species",
            "",
            (),
            "",
            lookalike_names=("Amanita persicina", "Amanita nonexistens", "Amanita x"),
        )
        taxa = {
            "Amanita muscaria": {"id": 1, "name": "Amanita muscaria", "rank": "species"},
            "Amanita persicina": {"id": 2, "name": "Amanita persicina", "rank": "species"},
            "Amanita": {"id": 9, "name": "Amanita", "rank": "genus"},
        }

        def autocomplete(name, per_page):
            if name == "Amanita x":
                raise RuntimeError("network")
            near_miss = {"id": 99, "name": name + " var. alba", "rank": "variety"}
            return {"results": [near_miss, *([taxa[name]] if name in taxa else [])]}

        client = Mock()
        client.get_taxa_autocomplete.side_effect = autocomplete
        client.get_observations.side_effect = lambda params, per_page: {
            "total_results": {1: 120, 2: 0}[params["taxon_id"]]
        }
        client.get_observation_species_counts.return_value = {
            "results": [
                {"count": 120, "taxon": {"name": "Amanita muscaria"}},
                {"count": 40, "taxon": {"name": "Amanita augusta"}},
            ]
        }
        records = codex.local_record_counts(
            observation, identification, client, codex.CodexCancellation()
        )
        params = client.get_observations.call_args_list[0].args[0]
        self.assertEqual(
            (params["lat"], params["lng"], params["radius"], params["verifiable"]),
            (37.77, -122.42, 100, "true"),
        )
        self.assertEqual(client.get_observations.call_args.kwargs, {"per_page": 0})
        self.assertEqual(
            client.get_observation_species_counts.call_args.args[0]["taxon_id"], 9
        )
        summary = records.summary()
        self.assertIn("Amanita muscaria (species): 120 verifiable records", summary)
        self.assertIn("Amanita persicina (species): 0 verifiable records", summary)
        self.assertIn("Amanita nonexistens: not found in iNaturalist", summary)
        self.assertIn("Amanita x: lookup failed", summary)
        self.assertIn("Amanita augusta: 40 verifiable records", summary)

        hidden = codex.local_record_counts(
            StudyObservation(43, "observer"), identification, Mock(), codex.CodexCancellation()
        )
        self.assertIn("no public coordinates", hidden.summary())

    def test_refine_sends_local_records_and_requested_crops(self):
        photos = [StudyPhoto(index, f"https://example.test/{index}") for index in (1, 2)]
        observation = StudyObservation(42, "observer", photos=photos)
        options = codex.CodexRunOptions("gpt-6.2-sol", "medium")
        initial = codex.CodexIdentification(
            "Amanita",
            "genus",
            "",
            (),
            "",
            zoom_requests=(
                codex.CodexZoomRequest(2, 0.1, 0.1, 0.2, 0.2, "stem base"),
                codex.CodexZoomRequest(5, 0.1, 0.1, 0.2, 0.2, "missing photo"),
            ),
        )
        conversation = codex.CodexIdentificationConversation(
            tuple(photos), (codex.CodexIdentificationTurn("Initial\n", options, initial),)
        )
        revised = {
            "name": "Amanita muscaria",
            "rank": "species",
            "evidence": "Warts and bulb.",
            "alternatives": [],
            "missing_evidence": "",
            "id_comment": "The red cap separates it from local A. augusta.",
            "lookalike_names": ["Amanita augusta"],
            "zoom_requests": [],
        }
        responses = iter(
            [
                {"reply": "Local records support A. muscaria.", "identification": revised},
                {"reply": "Yes.", "identification": None},
            ]
        )
        runs = []

        def save_photo(photo, path, *_):
            path.write_text(f"photo {photo.photo_id}", encoding="utf-8")
            return True

        def save_crop(photo, request, path, *_):
            path.write_text(f"crop {photo.photo_id} {request.feature}", encoding="utf-8")
            return True

        def run_codex(command, folder, prompt, _):
            images = [
                Path(command[index + 1]).read_text(encoding="utf-8")
                for index, argument in enumerate(command)
                if argument == "--image"
            ]
            schema = json.loads((folder / "schema.json").read_text(encoding="utf-8"))
            runs.append((prompt, images, schema))
            (folder / "response.json").write_text(
                json.dumps(next(responses)), encoding="utf-8"
            )

        records = codex.LocalRecords(
            100, (codex.LocalRecordCount("Amanita", "Amanita", "genus", 300),)
        )
        cancelled = codex.CodexCancellation()
        with (
            patch.object(codex, "_save_photo", side_effect=save_photo),
            patch.object(codex, "_save_crop", side_effect=save_crop),
            patch.object(codex, "_run_codex", side_effect=run_codex),
            patch.object(codex, "local_record_counts", return_value=records),
        ):
            refined = codex.refine_id_with_codex(
                "codex", observation, conversation, Mock(), Mock(), cancelled, options
            )
            later = codex.refine_with_codex(
                "codex", refined, "Sure?", Mock(), Mock(), cancelled, options
            )

        prompt, images, schema = runs[0]
        self.assertEqual(images, ["photo 1", "photo 2", "crop 2 stem base"])
        self.assertIn("Amanita (genus): 300 verifiable records", prompt)
        self.assertIn("Attached image 3: crop of photo 2 showing stem base", prompt)
        self.assertNotIn({"type": "null"}, schema["properties"]["identification"].get("anyOf", []))
        self.assertIn("Refine ID.", refined.turns[-1].question)
        self.assertEqual(
            refined.identification.apply_comment(),
            "The red cap separates it from local A. augusta.\n\n(Suggested by Codex.)",
        )
        # Later follow-ups keep sending the close-up crops.
        self.assertEqual(runs[1][1], images)
        self.assertEqual(later.crops, refined.crops)

    def test_refine_without_coordinates_or_model_and_with_full_crop_list(self):
        photos = (StudyPhoto(1, "https://example.test/1"),)
        zoom = codex.CodexZoomRequest
        old_crops = tuple(
            zoom(1, index / 10, 0.1, 0.1, 0.1, f"old {index}") for index in range(6)
        )
        repeated, new = old_crops[0], zoom(1, 0.8, 0.8, 0.1, 0.1, "new")
        identification = codex.CodexIdentification(
            "Amanita", "genus", "", (), "", zoom_requests=(repeated, new)
        )
        options = codex.CodexRunOptions("", "")
        conversation = codex.CodexIdentificationConversation(
            photos,
            (codex.CodexIdentificationTurn("Initial\n", options, identification),),
            old_crops,
        )
        runs = []

        def run_codex(command, folder, prompt, _):
            runs.append((command, prompt))
            (folder / "response.json").write_text(
                json.dumps(
                    {
                        "reply": "Done.",
                        "identification": {
                            "name": "Amanita",
                            "rank": "genus",
                            "evidence": "",
                            "alternatives": [],
                            "missing_evidence": "",
                            "id_comment": "",
                            "lookalike_names": [],
                            "zoom_requests": [],
                        },
                    }
                ),
                encoding="utf-8",
            )

        with (
            patch.object(codex, "_save_photo", return_value=True),
            patch.object(codex, "_save_crop", return_value=True),
            patch.object(codex, "_run_codex", side_effect=run_codex),
        ):
            refined = codex.refine_id_with_codex(
                "codex",
                StudyObservation(42, "observer", photos=list(photos)),
                conversation,
                Mock(),
                Mock(),
                codex.CodexCancellation(),
                options,
            )

        command, prompt = runs[0]
        self.assertFalse(any(arg.startswith("--model") for arg in command))
        self.assertNotIn("-c", command)
        self.assertIn("could not be\nchecked", prompt)
        self.assertNotIn("The counts are in the", prompt)
        self.assertNotIn("actually occur in this area", prompt)
        # The re-requested crop moves to the end instead of being evicted, and
        # the evicted ones are named.
        self.assertEqual(refined.crops, (*old_crops[2:], repeated, new))
        self.assertIn("old 1", refined.turns[-1].question)
        self.assertIn("no longer attached", refined.turns[-1].question)


class CodexDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_popout_shows_original_prompt_and_lets_user_retry_with_selected_model(self):
        options = codex.CodexRunOptions("gpt-6.2-sol", "medium")
        result = codex.CodexIdentification("Agaricus", "genus", "Free gills.", (), "")
        initial = codex.CodexIdentificationTurn("Initial prompt\n", options, result)
        parent = QWidget()
        with patch.object(
            codex_identification_panel,
            "codex_models",
            return_value=(
                codex.CodexModel("gpt-6.2-sol", ("medium", "high")),
                codex.CodexModel("gpt-6.2-astra", ("medium", "high")),
            ),
        ):
            dialog = CodexIdentificationDialog(
                42, codex.CodexIdentificationConversation((), (initial,)), parent
            )
        self.assertTrue(dialog.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        self.assertFalse(dialog.isModal())
        self.assertEqual(dialog._prompt.toPlainText(), initial.prompt)
        dialog.set_current_observation(False)
        self.assertFalse(dialog._apply.isEnabled())

        sent = Mock()
        dialog.followup_requested.connect(sent)
        dialog._model.setCurrentText("gpt-6.2-astra")
        dialog._effort.setCurrentText("high")
        dialog._question.setPlainText("What about Amanita?")
        dialog._send.click()
        request = codex.CodexRunOptions("gpt-6.2-astra", "high")
        sent.assert_called_once_with("What about Amanita?", request)
        # Switching to the CLI default model also leaves effort to the CLI.
        dialog._model.setCurrentIndex(dialog._model.findData(""))
        self.assertEqual(dialog._options(), codex.CodexRunOptions("", ""))
        dialog._model.setCurrentText("gpt-6.2-astra")
        dialog._effort.setCurrentText("high")
        dialog.set_request_state(busy=True)
        self.assertFalse(dialog._send.isEnabled())
        dialog.set_request_state(error="Codex timed out.")
        self.assertTrue(dialog._send.isEnabled())
        self.assertEqual(dialog._question.toPlainText(), "What about Amanita?")

        followup = codex.CodexIdentificationTurn(
            "Follow-up prompt",
            request,
            result,
            "What about Amanita?",
            "Compare the base.",
        )
        dialog.finish_followup(
            codex.CodexIdentificationConversation((), (initial, followup))
        )
        dialog._prompt_turn.setCurrentIndex(1)
        self.assertEqual(dialog._prompt.toPlainText(), followup.prompt)
        self.assertIn(followup.reply, dialog._transcript.toPlainText())
        self.assertEqual(dialog._question.toPlainText(), "")

        refine = Mock()
        dialog.refine_requested.connect(refine)
        dialog._question.setPlainText("Draft note")
        dialog._refine.click()
        refine.assert_called_once_with(request)
        dialog.finish_followup(
            codex.CodexIdentificationConversation((), (initial, followup)),
            clear_question=False,
        )
        self.assertEqual(dialog._question.toPlainText(), "Draft note")

        applied = Mock()
        dialog.suggestion_requested.connect(applied)
        dialog.set_current_observation(True)
        dialog._apply.click()
        applied.assert_called_once_with("Agaricus", "Suggested by Codex.")
        dialog.close()
