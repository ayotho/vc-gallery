import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vc_gallery_lib as lib
import vc_gallery_scan as scan


def test_prune_keeps_api_staged_drafts(tmp_path):
    """Drafts staged via POST /api/draft use synthetic <gallery>/.drafts/ paths.

    `.drafts` is a skipped scan dir, so the skipped-dir prune used to delete
    every staged draft on each rescan. Real rows under skipped dirs still go.
    """
    conn = lib.connect(tmp_path / 'test.db')
    draft_path = str(tmp_path / '.drafts' / 'shot_v1.mp4.draft.json')
    scaffold_path = str(tmp_path / 'production' / 'ui-dump.png')
    conn.execute("INSERT INTO assets (file_path, filename, media_type, size_bytes, status) VALUES (?, 'shot_v1.mp4', 'video', 0, 'draft')", (draft_path,))
    conn.execute("INSERT INTO assets (file_path, filename, media_type, size_bytes, status) VALUES (?, 'ui-dump.png', 'image', 10, 'review')", (scaffold_path,))
    removed = scan._prune_skipped_dir_assets(conn, tmp_path, tmp_path / 'log.jsonl')
    left = [r['file_path'] for r in conn.execute('SELECT file_path FROM assets')]
    assert removed == 1
    assert left == [draft_path]
    conn.close()
