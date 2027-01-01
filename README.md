# 🎨 image-pipeline

[![ci](https://github.com/Daegu-Agent-Crew/image-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/Daegu-Agent-Crew/image-pipeline/actions/workflows/ci.yml)

Daegu-Agent-Crew 공용 **이미지 제작 파이프라인**입니다.
**레퍼런스/캐릭터 SHA-256 고정 → 장면 배치 생성(`images` CLI) → Pillow 후조판(한글 캡션 · 크로마키/스프라이트 정규화 · 웹 최적화)** 을 세 개의 명령으로 묶습니다.

- 레퍼런스 이미지가 바뀌면(해시 불일치) **이미지를 한 장도 생성하지 않고 차단**합니다.
- 같은 입력(프롬프트 + 고정 토큰 + 레퍼런스 해시)이면 **캐시 manifest 로 건너뜁니다** — 다시 과금되지 않습니다.
- 실패하면 **지수 백오프**로 재시도하고, 모든 실행은 `receipt.json`(입력 해시 · 출력 경로 · 출력 SHA-256 · 소요시간 · 상태)으로 남습니다.
- 의존성은 `Pillow` + `numpy` 뿐입니다(테스트는 표준 라이브러리 `unittest`, 한글 글리프 확인용 `fontTools` 는 선택).

## 5줄로 시작

```bash
git clone https://github.com/Daegu-Agent-Crew/image-pipeline.git && cd image-pipeline
python3 -m pip install pillow numpy fonttools        # 한글 폰트가 없으면: sudo apt-get install -y fonts-nanum fonts-noto-cjk
python3 -m unittest discover -s tests -t . -v        # 단위 테스트 (CI 와 동일)
python3 -m pipeline.spec verify demo/character-spec.json   # 레퍼런스 해시 고정 확인
python3 -m pipeline.run_batch --spec demo/character-spec.json --scenes demo/scenes.json --out-dir demo/out --dry-run
```

`--dry-run` 이 계획을 보여 주면 `--dry-run` 만 떼고 실행합니다 (`images` CLI 가 있는 환경).
`images` CLI 는 `--prompt <텍스트> [--edit <레퍼런스>]... --out <경로>` 로 호출하고
`{"ok": true, "data": {"path": "..."}}` 한 줄 JSON 을 출력하는 실행기입니다.
다른 실행기를 쓸 때는 `--images-cmd "내_명령 ..."` 으로 같은 계약만 맞춰 끼우면 됩니다.

## 구성

| 파일 | 하는 일 |
|---|---|
| `pipeline/spec.py` | `character-spec.json` 로더 · 스키마 검증 · SHA-256 고정 대조 (`pin`, `verify` CLI) |
| `pipeline/run_batch.py` | `scenes.json` 배치 실행기 — `images` 호출 · 재시도 · 캐시 manifest · `receipt.json` (`--verify-receipt`) |
| `pipeline/postprocess.py` | Pillow 후처리 — 한글 캡션 오버레이 · 크로마키 제거/스프라이트 정규화 · 웹 최적화 |
| `character-spec.schema.json` | `character-spec.json` 의 JSON Schema (draft 2020-12) |
| `demo/` | 공식 캐릭터 시트 1장 + 실제 `images` 호출 1장으로 끝까지 돌린 데모 (레퍼런스 → 장면 → 후조판) |
| `tests/` | 71개 `unittest` (해시 불일치 차단 · 캐시 스킵 · 백오프 재시도 · 오버레이 · 크로마키 · 최적화) |

---

## 1) 레퍼런스 명세 — `character-spec.json`

```json
{
  "schema_version": 1,
  "specs": {
    "teumsae": {
      "kind": "character",
      "display_name": "틈새 탐사대 (Teumsae Expedition Team) — 파이프라인 데모 캐릭터",
      "reference_image": "references/teumsae-v1.png",
      "reference_sha256": "2a01cea4ae86000c689c529e882bb704fc5a430a9f1d676a0e008b5ea2c94950",
      "prompt_tokens": [
        "Teumsae Expedition Team: three small original storybook creatures drawn in matte gouache with thin brown outlines",
        "Doumong: the largest and stoutest, an oatmeal-furred burrowing mammal with low small round ears, a wide brown snout, three tufts of hair, broad shovel-shaped brown paws, short legs and a short rusty-red explorer jacket with a notebook in its pocket",
        "Liru: slim and smaller than Doumong, a slate-blue glider with a cream face and chest, short leaf-shaped ears tilted outward, a long flat paddle tail with two cream bands and a mustard tool belt",
        "Copin: the tiniest, a terracotta lantern-beetle creature (not a robot) with cream window patches on its round shell glowing soft amber, two short antennae tipped with cream cubes, small arms and four small walking legs, thin wings when flying",
        "calm muted oatmeal, slate-blue and terracotta palette, warm soft lighting, bright ivory paper background"
      ],
      "forbidden": [
        "text", "lettering", "watermark", "signature", "speech bubbles", "additional characters",
        "neon colors", "dark vignette", "harsh saturation", "photorealism"
      ],
      "attach_reference": true
    }
  }
}
```

| 필드 | 필수 | 뜻 |
|---|---|---|
| `kind` | ✅ | `"character"`(인물 레퍼런스) 또는 `"style"`(화풍 레퍼런스) |
| `reference_image` | ✅ | 원본 레퍼런스 경로. 상대 경로는 `character-spec.json` 이 있는 디렉터리 기준 |
| `reference_sha256` | ✅ | 레퍼런스 파일의 SHA-256(소문자 64자리). **다르면 실행 차단** |
| `prompt_tokens` | ✅ | 모든 장면 프롬프트에 고정으로 붙는 정체성/화풍 토큰 |
| `forbidden` | ✅ | 장면에 절대 넣지 않는 금지 요소 (`Never include: ...` 로 붙음, 빈 배열 허용) |
| `display_name` · `description` | | 사람이 읽는 이름/메모 (`description` 은 해시 지문에 영향 없음) |
| `defaults` · `attach_reference` | | 기본값 메모 · `false` 면 레퍼런스 이미지를 첨부하지 않고 토큰만 사용 |

```bash
python3 -m pipeline.spec pin path/to/reference.png          # {"ok": true, "sha256": "..."} → reference_sha256 에 붙여넣기
python3 -m pipeline.spec verify demo/character-spec.json    # 전체 검증 (특정 id 만: --spec-id teumsae)
```

`verify` 는 통과 시 `0`, 해시 불일치·파일 없음 시 `1`, 명세 구조 오류 시 `2` 로 끝납니다.

## 2) 장면 배치 — `scenes.json` → `pipeline.run_batch`

```json
{
  "schema_version": 1,
  "spec_id": "teumsae",
  "defaults": {"use_reference": true},
  "scenes": [
    {
      "id": "scene-01-base",
      "prompt": "A single storybook illustration (one full scene, not a character sheet, no title or name labels): the three Teumsae expedition friends spend the morning in their base, where a glass greenhouse, a warm library and a gear-filled mechanical workshop meet ...",
      "out": "scene-01.png",
      "metadata": {"caption": "틈새 탐사대의 아침 공방\n레퍼런스 고정 · 배치 생성 · 한글 후조판"}
    }
  ]
}
```

- 장면마다 `prompt` + `prompt_tokens` + 레퍼런스 지시 + `forbidden` 이 결정적으로 조립됩니다.
- `use_reference: false` 면 `--edit` 없이 토큰만으로 생성합니다. `extra_references: ["refs/boat.png", ...]` 로 장면별 참고 이미지를 추가할 수 있습니다(레퍼런스 순서대로 `--edit`).
- `out` 은 `out-dir` 안의 상대 경로여야 합니다(`..`·절대 경로 거부).

```bash
python3 -m pipeline.run_batch --spec demo/character-spec.json --scenes demo/scenes.json \
    --out-dir demo/out --workspace-root /path/to/workspace
```

| 옵션 | 기본 | 설명 |
|---|---|---|
| `--workspace-root` | 현재 디렉터리 | `images` 에 넘길 `--edit`/`--out` 상대 경로의 기준 루트 |
| `--max-attempts` / `--backoff-base` / `--backoff-max` | `3` / `2.0` / `30.0` | 실패 시 재시도 횟수와 지수 백오프(초): `base × 2^(n-1)`, 상한 `max` |
| `--timeout` | `420` | `images` 1회 호출 제한 시간(초) |
| `--force` | 꺼짐 | 캐시를 무시하고 다시 생성 |
| `--dry-run` | 꺼짐 | 호출·파일 기록 없이 계획(입력 해시·실행 명령·캐시 적중)만 출력 |
| `--only a,b` / `--fail-fast` | | 일부 장면만 실행 / 첫 실패에서 중단 |
| `--verify-receipt receipt.json --base-dir .` | | 영수증의 출력 경로·SHA-256 을 디스크와 다시 대조 |

**캐시 키(입력 해시)** = `spec_id` · `spec 지문(레퍼런스 해시 + 토큰 + 금지 요소 + 기본값)` · 최종 프롬프트 · 첨부 레퍼런스들의 SHA-256(순서 포함). 같은 해시의 산출물이 있고 파일 해시가 일치하면 `images` 를 부르지 않고 `cached` 로 기록합니다. 산출물이 변조·삭제되면 그 장면만 다시 생성합니다.

**종료 코드**: 모두 생성/캐시 `0` · 실패 장면 있음 `1` · 명세/입력 오류(해시 불일치 포함) `2`.

`receipt.json` 발췌(실제 데모 실행):

```json
{
  "schema_version": "1.0",
  "tool": {"name": "image-pipeline", "version": "0.1.0"},
  "spec": {"file": "demo/character-spec.json", "spec_id": "teumsae",
           "reference_image": "references/teumsae-v1.png",
           "reference_sha256": "2a01cea4ae86000c689c529e882bb704fc5a430a9f1d676a0e008b5ea2c94950",
           "fingerprint": "af53f20bff83da52345677ae8e7b531b17c444a853aefc1d9d8b7d21e12701da"},
  "summary": {"total": 1, "generated": 1, "cached": 0, "failed": 0, "planned": 0},
  "scenes": [{
    "id": "scene-01-base", "status": "generated",
    "input_hash": "320986240c51eef29b32c171d417b8e836c2d6ad94e7a99c422863100c247338",
    "out": "scene-01.png",
    "out_sha256": "dc2362e5fa189095e823c3e299b8dde9b202052f2812df840154ed0359b11eaf",
    "out_bytes": 1991202, "attempts": 1, "duration_s": 13.711, "error": null
  }]
}
```

## 3) 후처리 — `pipeline.postprocess`

```bash
# 한글 캡션 오버레이 (박스·줄바꿈·테두리, 자동 축소)
python3 -m pipeline.postprocess overlay --src demo/out/scene-01.png --dst demo/post/scene-01-caption.png \
    --text "틈새 탐사대의 아침 공방
레퍼런스 고정 · 한글 후조판" --position bottom --font-size 50 --box-color "#0B1B33CC" --box-padding 28

# 크로마키 제거 (단독)
python3 -m pipeline.postprocess chroma --src in.png --dst out.png --key auto --tolerance 45 --softness 18

# 스프라이트 시트 정규화: 크로마키 제거 → 프레임별 크롭 → 셀 정규화 → 바닥 앵커 → alpha 비율 QA
python3 -m pipeline.postprocess spritesheet --src demo/references/teumsae-v1.png \
    --dst demo/post/teumsae-sprite-256.png --cols 1 --rows 1 --cell 256x256 --key auto

# 웹 배포 최적화: 리사이즈 + WebP/JPEG(+ max-bytes 맞춤 품질 조정)
python3 -m pipeline.postprocess optimize --src demo/post/scene-01-caption.png \
    --dst demo/post/scene-01-caption.webp --max-dim 1280 --format webp --quality 82
```

- **한글 폰트 탐색**: `--font` → 환경변수 `IMAGE_PIPELINE_KO_FONT` → 알려진 경로(Noto Sans CJK KR, 나눔고딕, Apple SD Gothic Neo, 맑은 고딕…) → 폰트 디렉터리 검색 → `fc-list :lang=ko`. `fontTools` 가 있으면 cmap 으로 한글 글리프를 실제 확인합니다. 못 찾으면 설치·지정 방법을 담은 `KoreanFontNotFoundError` 로 명시적으로 멈춥니다.
- **크로마키**: `--key auto` 는 네 모서리 중 가장 균일한 패치의 중앙값을 배경색으로 추정. `tolerance` 이내는 alpha 0, `softness` 폭만큼 부드럽게 올리고, `despill` 이 경계의 배경색 번짐을 깎아 냅니다.
- **스프라이트 QA**: 프레임별 `alpha_ratio`(스프라이트 박스 안의 불투명 비율)와 `cell_fill_ratio`(셀 면적 대비). 빈 셀(`empty`), 거의 빈 셀(`alpha_low`), 배경 제거 실패 의심(`alpha_high`)을 `warnings` 로 남기고, 하나라도 있으면 CLI 종료 코드 `1`.
- **최적화**: `--max-bytes` 를 주면 품질을 `--min-quality` 까지 낮추고, 그래도 넘치면 0.75배씩 줄여 맞춥니다(`within_limit`).

Python API 로 쓸 때:

```python
from pipeline.postprocess import overlay_text, normalize_sprite_sheet, optimize_for_web

overlay_text("in.png", "한글 캡션", "out.png", position="bottom", font_size=48)
sheet = normalize_sprite_sheet("sheet.png", cols=4, rows=2, cell_size=(256, 256), key_color="#00FF00")
sheet["image"].save("sheet-norm.png"); print(sheet["ok"], sheet["warnings"])
info = optimize_for_web("out.png", "out.webp", max_dimension=1600, format="webp", max_bytes=200_000)
```

## 데모 실측 (공식 캐릭터 시트 1장 + 실제 `images` 호출 1장)

| 단계 | 명령 | 결과 |
|---|---|---|
| ① 레퍼런스 | ai-agent-news 공식 캐릭터 시트 `teumsae-v1.png`(두몽·리루·코핀)를 `demo/references/`에 그대로 복사 | `demo/references/teumsae-v1.png` 1536×1024 (2.70 MB) · SHA-256 `2a01cea4…` |
| ② 장면 배치 | `pipeline.run_batch` (레퍼런스 `--edit` 첨부) | `demo/out/scene-01.png` 1344×756 (1.99 MB) · SHA-256 `dc2362e5…` · 1회 시도 13.71 s · `demo/out/receipt.json` |
| ③ 캐시 확인 | 같은 입력으로 재실행(복사본에서) | `cached` 1건 · `images` 호출 0회 |
| ④ 한글 후조판 | `pipeline.postprocess overlay` | `demo/post/scene-01-caption.png` (2.15 MB) |
| ⑤ 스프라이트 | `pipeline.postprocess spritesheet --cell 256x256` | `demo/post/teumsae-sprite-256.png` (시트 전체 1×1 셀) 256×256 RGBA · `alpha_ratio` 0.661 · `ok: true` |
| ⑥ 웹 최적화 | `pipeline.postprocess optimize` | `demo/post/scene-01-caption.webp` 215 KB(원본의 10.0%) · `.jpg` 262 KB · `teumsae-sprite-256.webp` 30 KB |

`python3 -m pipeline.run_batch --verify-receipt demo/out/receipt.json --base-dir .` → `{"ok": true, "checked": 1, "failures": []}`.

## 다음 제작물에 붙이는 법

새 제작물 디렉터리에 `assets-from-pipeline/` 처럼 하위 폴더를 만들고, 레퍼런스 이미지를 `references/` 에 둔 뒤 `character-spec.json` · `scenes.json` 을 복사해 고치면 됩니다.

```text
my-deliverable/
  references/<character>.png       ← 레퍼런스 원본 (해시 고정 대상, 커밋)
  character-spec.json              ← python -m pipeline.spec pin 으로 SHA-256 채움
  scenes.json                      ← 장면 목록
  out/                             ← 생성 원본 + manifest.json + receipt.json (커밋)
  web/                             ← optimize 결과 (WebP/JPEG)
```

- **ai-agent-news 그림책**: `kind: "character"` + 캐릭터 시트 1장(단색 배경 권장) → 페이지마다 `scenes.json` 장면(레퍼런스 첨부) → `overlay` 로 쪽번호·캡션 → `optimize --max-dim 1200 --format webp`. 앞 페이지를 참조하고 싶으면 `extra_references` 에 이전 페이지 경로를 넣습니다. 발행 전 `receipt.json` 의 `out_sha256` 을 그대로 `artifact-gate` 선언에 쓸 수 있습니다(아래).
- **게임 스프라이트**: 레퍼런스(또는 포즈 시트)를 `spritesheet --cols N --rows M --cell 256x256 --key "#00FF00"` 로 정규화 → 바닥 앵커 정렬과 `alpha_ratio`/`warnings` 로 배경 제거 실패를 걸러 냅니다. 결과는 transparent RGBA PNG, `optimize --format webp` 로 WebP 아틀라스도 가능.
- **주간 카드 / 썸네일**: 장면 생성 → `overlay --position bottom --max-width-ratio 0.86` 로 제목·부제 → `optimize --max-bytes 180000 --format webp`.

### artifact-gate 연동

`receipt.json` 은 artifact-gate 선언의 `files.items[].sha256` 에 그대로 옮겨 적을 수 있는 해시를 갖습니다.

```yaml
checks:
  files:
    items:
      - path: demo/out/scene-01.png
        min_bytes: 100000
        sha256: dc2362e5fa189095e823c3e299b8dde9b202052f2812df840154ed0359b11eaf
      - path: demo/post/scene-01-caption.webp
        min_bytes: 20000
```

## CI

`.github/workflows/ci.yml` — Python 3.11 / 3.12 매트릭스에서 `fonts-nanum` 설치 후
`python3 -m unittest discover -s tests -t . -v` 를 돌리고, 데모 `character-spec.json` 해시 검증 · `--verify-receipt` · 후처리 3종 CLI 스모크까지 실행합니다.

## 보안 메모

- 저장소에는 토큰·키·개인정보가 없습니다. 생성 도구의 인증 정보는 환경(CLI)에만 있고, 파이프라인은 프롬프트·파일 경로·해시만 다룹니다.
- `receipt.json` 에는 절대 경로를 남기지 않습니다(레퍼런스는 선언 경로, 출력은 `out-dir` 기준 상대 경로).
- 레퍼런스 파일을 바꾸려면 의도적으로 `pipeline.spec pin` → `reference_sha256` 갱신을 거쳐야 합니다. 그 전까지는 실행이 차단됩니다.

## 생성 이미지 기록란

이미지를 만들 때마다 **사용한 프롬프트 + GitHub에 올라간 실제 이미지 URL**을 한 줄씩 남기는 기록란입니다. 각 에이전트(대구루·라이카·레노버)가 자기 방식으로 병렬 생성하고, 서버·큐 없이 기록만 이곳에 모읍니다.

- 기록 파일: [`logs/images.jsonl`](logs/images.jsonl) · 규칙과 한 줄 예시: [`logs/README.md`](logs/README.md)
- **공개 이미지**는 이곳(`image-pipeline`)에, **비공개·민감 이미지**는 비공개 저장소 `Daegu-Agent-Crew/team-memory`의 `context/image-log/private-images.jsonl`에 기록합니다.
