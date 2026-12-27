import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import yaml
from unittest.mock import patch

import config_loader
import reindex_all
from rag_server import table_parquet, table_query, tools
from storage import vector_store


class InstalledHomeTests(unittest.TestCase):
    def test_reset_validates_both_targets_before_any_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "input"
            corpus.mkdir()
            (root / "store" / "documents_1024.lance").mkdir(parents=True)
            for lance, meta, roots in [
                ("", "metadata.db", [str(corpus)]),
                ("store", "input", [str(corpus)]),
                ("store", "store/metadata.db", [str(corpus)]),
                ("store", "metadata.db", []),
                ("store", "metadata.db", [str(root / "missing")]),
                ("store", ".", [str(corpus)]),
            ]:
                cfg = {"storage": {"lancedb_path": lance, "metadata_db": meta},
                       "watched_folders": roots}
                with patch("shutil.rmtree") as remove, patch.object(Path, "unlink") as unlink:
                    with self.assertRaises(ValueError):
                        reindex_all.reset_store(cfg, root)
                    remove.assert_not_called()
                    unlink.assert_not_called()

    def test_init_preserves_an_existing_config_and_all_consumers_share_one_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "Проект с пробелами"
            command = [sys.executable, str(config_loader.ROOT / "main.py"), "--init", str(folder)]
            raw = subprocess.check_output(command, cwd=tmp)
            entry = json.loads(raw)["mcpServers"]["flying-rag"]
            config = folder / "config.yaml"
            self.assertTrue(config.is_file())
            self.assertEqual(yaml.safe_load(config.read_bytes())["watched_folders"], [])
            config.write_text("storage: {lancedb_path: v, metadata_db: m.db}\n", encoding="utf-8")
            subprocess.check_output(command, cwd=tmp)
            with patch.dict(os.environ, entry["env"]):
                self.assertEqual(tools._db_paths(), (folder / "v", folder / "m.db"))
                self.assertEqual(vector_store._get_sqlite_path(), folder / "m.db")
                self.assertEqual(table_query._meta_db(), folder / "m.db")
                self.assertEqual(table_parquet._store_dir(), folder / "data/table_parquet")
                self.assertEqual(reindex_all.load_config()["storage"]["metadata_db"], "m.db")
