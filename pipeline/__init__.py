"""Daegu-Agent-Crew 이미지 제작 파이프라인.

모듈 구성:
- ``pipeline.spec``        캐릭터/화풍 레퍼런스 명세 로더 + SHA-256 고정 검증
- ``pipeline.run_batch``   장면(scene) 배치 생성기 (images CLI 호출·재시도·캐시·영수증)
- ``pipeline.postprocess`` Pillow 후처리 (한글 캡션 오버레이·크로마키/스프라이트 정규화·웹 최적화)
"""

__version__ = "0.1.0"
PIPELINE_NAME = "image-pipeline"
PIPELINE_VERSION = __version__
