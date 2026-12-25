"""Music controls run in the real Mini App JS; smoke tests need only Node."""
from pathlib import Path
import json
import re
import subprocess

STATIC = Path(__file__).resolve().parents[1] / "src" / "webapp" / "static"
APP = (STATIC / "app.js").read_text()
HTML = (STATIC / "index.html").read_text()


def functions(*names: str) -> str:
    result = []
    for name in names:
        start = APP.index(f"function {name}(")
        end = APP.find("\nfunction ", start + 1)
        # Some functions are preceded by 'async'. Our pure helpers are followed
        # by normal function declarations; stop at their closing column-zero brace.
        end = APP.index("\n}", start) + 2
        result.append(APP[start:end])
    return "\n".join(result)


def execute(code: str):
    out = subprocess.run(["node", "-e", code], capture_output=True, check=True, text=True)
    return json.loads(out.stdout)


def test_initial_music_sources_only_send_autopick_when_selected_and_keep_zero_volume():
    code = functions("normalizedMusicVolume", "initialMusicMode", "initialMusicOptions", "musicReadyToStart")
    results = execute(code + """
      const state = {music:{own:false,status:"empty"}, options:{music:false,music_volume:0}, accent:"theme"};
      const out = [initialMusicMode(), initialMusicOptions(), musicReadyToStart()];
      state.options.music=true; out.push(initialMusicMode(), initialMusicOptions().music);
      state.music.own=true; out.push(initialMusicMode(), initialMusicOptions().music, musicReadyToStart());
      state.music.status="ready"; state.music.id="synthetic"; out.push(musicReadyToStart());
      state.options.music_volume=123; out.push(initialMusicOptions().music_volume);
      console.log(JSON.stringify(out));
    """)
    assert results == ["off", {"music": False, "music_volume": 0, "accent": "theme"}, True,
                       "auto", True, "own", False, False, True, 100]


def test_editor_source_selection_mutually_exclusive_and_music_volume_is_not_removed():
    code = functions("editorMusicSource", "clearEditorMusicSource")
    result = execute(code + """
      const initial = {music:{track:"local",off:false}};
      const edits = {music_upload:"test",music_volume:0,scenes:{}};
      const out=[editorMusicSource(initial,{}),editorMusicSource(initial,{music:"off"}),
        editorMusicSource(initial,{music_auto:true}),editorMusicSource(initial,edits),
        editorMusicSource({music:{off:true}},{music:"on"})];
      clearEditorMusicSource(edits); out.push(edits);
      console.log(JSON.stringify(out));
    """)
    assert result == ["current", "off", "auto", "own", "current", {"music_volume": 0, "scenes": {}}]


def test_initial_source_and_explicit_authorized_link_markup_are_present():
    assert set(re.findall(r'data-music-mode="([^"]+)"', HTML)) == {"off", "auto", "own"}
    assert 'id="music-file"' in HTML and 'id="music-rights"' in HTML
    assert 'id="music-volume"' in HTML and 'type="range"' in HTML
    assert 'rights_confirmed: true' in APP
    assert '"/api/music-upload"' in APP
    assert 'if (initialMusicMode() === "own") body.music_id = state.music.id' in APP
