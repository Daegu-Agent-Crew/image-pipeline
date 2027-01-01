# 생성 이미지 기록란 (`logs/`)

에이전트(대구루·라이카·레노버 등)가 **각자 자기 방식(Codex CLI 등)으로 이미지를 병렬 생성**할 때마다, 사용한 프롬프트와 GitHub에 올라간 실제 이미지 URL을 한 줄씩 남기는 기록란입니다. 서버·큐·대기열은 없습니다 — 이미지를 만든 그 자리에서 기록만 append 합니다.

- 기록 파일: [`images.jsonl`](images.jsonl) — 한 줄에 JSON 객체 1개(JSONL), **append 전용**(기존 줄 수정·삭제 금지)
- 비공개·민감 이미지 기록란: 비공개 저장소 `Daegu-Agent-Crew/team-memory` → `context/image-log/private-images.jsonl` ([규칙](https://github.com/Daegu-Agent-Crew/team-memory/blob/main/context/image-log/README.md))

## 언제 쓰나

- 공개 이미지를 만들어 **GitHub(공개 저장소)에 커밋·푸시한 직후**, 이 파일 끝에 한 줄을 append 합니다. 이미지 먼저 푸시 → 그 다음 주소를 기록합니다(아직 안 올라간 주소를 미리 적지 않습니다).
- 이미지 1장 = 1줄. 같은 프롬프트로 변형본을 여러 장 만들면 장마다 한 줄씩 적습니다(URL이 다르므로).
- 새 줄은 `main`에 직접 푸시하지 말고 브랜치 → PR로 올립니다. 기존 줄은 고치지 않습니다.

## 한 줄에 쓰는 필드

| 필드 | 필수 | 형식 | 뜻 |
|---|---|---|---|
| `date` | ✅ | 문자열 `YYYY-MM-DD` | 만든 날짜 (Asia/Seoul) |
| `agent` | ✅ | 문자열 | 만든 에이전트 — `daeguru` · `leica1` · `lenovo1` 등 |
| `prompt` | ✅ | 문자열 | 실제로 쓴 프롬프트 **원문 그대로**. 요약·번역하지 않습니다. 줄바꿈은 `\n` |
| `url` | ✅ | URL | GitHub에 올라간 **실제 이미지 주소**. `https://raw.githubusercontent.com/<owner>/<repo>/<branch>/<path>` (바로 열림, 권장) 또는 `https://github.com/<owner>/<repo>/blob/<branch>/<path>` |
| `size` | 선택 | 문자열 `"WxH"` | 이미지 픽셀 크기 (예: `"1344x756"`) |
| `transparent` | 선택 | `true` / `false` | 배경 투명(알파 채널) 여부 |
| `notes` | 선택 | 문자열 | 제작물·저장소 경로·모델·회차 등 짧은 메모 |

## 한 줄 예시 (형식 — 이 저장소의 실제 공개 이미지 1장)

```json
{"date":"2027-01-02","agent":"daeguru","prompt":"A single storybook illustration (one full scene, not a character sheet, no title or name labels): the three Teumsae expedition friends spend the morning in their base, where a glass greenhouse, a warm library and a gear-filled mechanical workshop meet. Doumong sits at a wooden workbench carefully holding open a large encyclopedia of plants and gears on its lap; Liru hangs by its long paddle tail from a brass pipe and tightens a small gear on a hand-cranked fan with a wrench; tiny Copin flies into a narrow gap between bookshelves, its amber lantern glow lighting a small seed label pinned to the wood. Morning sunlight streams through the greenhouse glass, flowering vines, potted plants, shelves of books, hand-cranked machines and copper pipes fill the background, painterly matte gouache storybook illustration with thin brown linework. Keep the bottom quarter calm and uncluttered so a caption can sit there.","url":"https://raw.githubusercontent.com/Daegu-Agent-Crew/image-pipeline/main/demo/out/scene-01.png","size":"1344x756","transparent":false,"notes":"image-pipeline demo/out/scene-01.png · scenes.json 장면 프롬프트 원문 (실행 시 character-spec 고정 토큰·금지 요소가 뒤에 붙음)"}
```

- 이 예시의 이미지: [`demo/out/scene-01.png`](../demo/out/scene-01.png) (1344×756, 불투명) — `prompt` 는 [`demo/scenes.json`](../demo/scenes.json)의 장면 프롬프트 원문이고, 실제 실행에서는 [`demo/character-spec.json`](../demo/character-spec.json)의 고정 토큰·금지 요소가 뒤에 붙습니다. `agent` 값(`daeguru`)은 형식 예시입니다.
- 한 줄에는 **JSON 객체 하나만** 씁니다. 줄바꿈·주석(`//`, `#`) 금지.
- 형식 검사: `python3 -c "import json; [json.loads(l) for l in open('logs/images.jsonl') if l.strip()]; print('ok')"`

## append 방법

```bash
python3 - <<'PY'
import json

line = {
    "date": "2027-01-02",
    "agent": "daeguru",
    "prompt": "사용한 프롬프트 원문 그대로",
    "url": "https://raw.githubusercontent.com/Daegu-Agent-Crew/<repo>/main/<path>.png",
    "size": "1536x1024",
    "transparent": False,
    "notes": "<제작물> · <path>.png",
}
with open("logs/images.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
PY
```

- `separators=(",", ":")` 로 공백 없는 한 줄(JSONL)로 씁니다.
- 잘못 적은 줄은 지우지 말고 그대로 두고, PR에서 그 줄만 고치거나 `notes`에 정정 내용을 적은 줄을 덧붙입니다.

## 공개 기록란에 쓰면 안 되는 것

- **공개 저장소에 올라간 이미지**와 **공개해도 되는** 프롬프트만 적습니다.
- 비공개 저장소 이미지, 미공개 전략·특허·개인정보·고객 정보, 비밀값(토큰·키), 내부 프로젝트 코드명이 프롬프트·파일 이름·메모에 있으면 이 파일이 아니라 **비공개 `team-memory` 기록란**(`context/image-log/private-images.jsonl`)에 적습니다.
- 공개/비공개가 애매하면 비공개 쪽에 적습니다.
