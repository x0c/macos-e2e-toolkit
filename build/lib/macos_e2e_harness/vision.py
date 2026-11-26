"""Pixel-level visual regression for one window buffer.

Everything is window-scoped: the screenshot comes from `screencapture -l`,
templates are matched inside that buffer, and every coordinate is converted back
through the measured Retina scale (px / pt).
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import cv2
import numpy as np
from PIL import Image, ImageDraw
from pixelmatch import pixelmatch

from .app_lifecycle import AppLifecycle
from .errors import CaptureError, E2EError
from .windows import WindowInfo, capture_window, ensure_drawable, occlusion_ratio

SCHEMA = 1


def _now_id() -> str:
    return time.strftime("%Y%m%dT%H%M%S")


@dataclass
class Shot:
    name: str
    image: Image.Image
    path: Path
    window: WindowInfo
    scale_x: float
    scale_y: float
    occlusion: float = 0.0

    def px_to_window_point(self, x: float, y: float) -> tuple[float, float]:
        return (x / self.scale_x, y / self.scale_y)

    def px_to_screen_point(self, x: float, y: float) -> tuple[float, float]:
        lx, ly = self.px_to_window_point(x, y)
        return (lx + self.window.x, ly + self.window.y)

    def window_point_to_px(self, x: float, y: float) -> tuple[float, float]:
        return (x * self.scale_x, y * self.scale_y)


@dataclass
class Match:
    name: str
    score: float
    bbox_px: tuple[int, int, int, int]
    center_px: tuple[float, float]
    center_window_point: tuple[float, float]
    center_screen_point: tuple[float, float]
    matched_scale: float
    shot: Shot | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "score": round(self.score, 4),
            "bbox_px": list(self.bbox_px),
            "center_px": [round(v, 1) for v in self.center_px],
            "center_window_point": [round(v, 2) for v in self.center_window_point],
            "center_screen_point": [round(v, 2) for v in self.center_screen_point],
            "matched_scale": self.matched_scale,
        }


@dataclass
class DiffResult:
    name: str
    status: str
    diff_ratio: float
    max_diff_ratio: float
    ssim: float | None
    diff_pixels: int
    total_pixels: int
    bbox_px: list[int] | None
    paths: dict[str, str] = field(default_factory=dict)
    shot: Shot | None = None

    @property
    def passed(self) -> bool:
        return self.status in {"baseline_created", "match"}


def _np(image: Image.Image) -> np.ndarray:
    return np.asarray(image.convert("RGB"), dtype=np.uint8)


def _apply_masks(image: Image.Image, mask_rects: Sequence[Sequence[int]] | None) -> Image.Image:
    if not mask_rects:
        return image
    out = image.copy()
    draw = ImageDraw.Draw(out)
    for rect in mask_rects:
        x, y, w, h = [int(v) for v in rect]
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=(128, 128, 128))
    return out


def _ssim(a: Image.Image, b: Image.Image) -> float:
    ga = np.asarray(a.convert("L"), dtype=np.float64)
    gb = np.asarray(b.convert("L"), dtype=np.float64)
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    k = (11, 11)
    mu_a = cv2.GaussianBlur(ga, k, 1.5)
    mu_b = cv2.GaussianBlur(gb, k, 1.5)
    mu_a2, mu_b2, mu_ab = mu_a**2, mu_b**2, mu_a * mu_b
    sigma_a = cv2.GaussianBlur(ga**2, k, 1.5) - mu_a2
    sigma_b = cv2.GaussianBlur(gb**2, k, 1.5) - mu_b2
    sigma_ab = cv2.GaussianBlur(ga * gb, k, 1.5) - mu_ab
    numerator = (2 * mu_ab + c1) * (2 * sigma_ab + c2)
    denominator = (mu_a2 + mu_b2 + c1) * (sigma_a + sigma_b + c2)
    map_ = numerator / denominator
    return float(map_.mean())


class RunRecorder:
    """One run directory + manifest.json that an agent can inspect afterwards."""

    def __init__(self, root: str | Path, update_baselines: bool | None = None) -> None:
        self.root = Path(root)
        self.run_id = _now_id()
        self.dir = self.root / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.steps: list[dict[str, Any]] = []
        self.context: dict[str, Any] = {}
        self.update_baselines = (
            update_baselines
            if update_baselines is not None
            else str(__import__("os").environ.get("E2E_UPDATE_BASELINES", "")).lower() in {"1", "true", "yes"}
        )

    def set_context(self, **values: Any) -> None:
        self.context.update(values)

    def step_dir(self, name: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in name)
        path = self.dir / safe
        path.mkdir(parents=True, exist_ok=True)
        return path

    def add_step(self, name: str, **values: Any) -> dict[str, Any]:
        step = {"name": name, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **values}
        self.steps.append(step)
        return step

    @property
    def manifest_path(self) -> Path:
        return self.dir / "manifest.json"

    def finalize(self, status: str = "completed", **extra: Any) -> Path:
        manifest = {
            "schema": SCHEMA,
            "run_id": self.run_id,
            "status": status,
            "toolkit": "macos-e2e-toolkit",
            "context": self.context,
            "steps": self.steps,
            **extra,
        }
        self.manifest_path.write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
        latest = self.root / "latest"
        try:
            if latest.is_symlink() or latest.exists():
                latest.unlink()
            latest.symlink_to(self.dir.name)
        except OSError:
            pass
        return self.manifest_path


class Vision:
    def __init__(
        self,
        app: AppLifecycle,
        recorder: RunRecorder,
        tests_dir: str | Path | None = None,
        baseline_dir: str | Path | None = None,
        template_dir: str | Path | None = None,
    ) -> None:
        self.app = app
        self.recorder = recorder
        base = Path(tests_dir) if tests_dir else Path.cwd() / "Tests" / "E2E"
        self.baseline_dir = Path(baseline_dir) if baseline_dir else base / "baselines"
        self.template_dir = Path(template_dir) if template_dir else base / "templates"
        self.baseline_dir.mkdir(parents=True, exist_ok=True)
        self.template_dir.mkdir(parents=True, exist_ok=True)

    # --- capture ---------------------------------------------------------
    def capture(self, name: str = "window") -> Shot:
        step = self.recorder.step_dir(name)
        out = step / "actual.png"
        window = self.app.refresh_window()
        ensure_drawable(window)
        image = capture_window(window.window_id, out)
        if window.width <= 0 or window.height <= 0:
            raise CaptureError(f"window {window.window_id} has invalid bounds")
        occluded = occlusion_ratio(window.window_id)
        shot = Shot(
            name=name,
            image=image,
            path=out,
            window=window,
            scale_x=image.width / window.width,
            scale_y=image.height / window.height,
            occlusion=occluded,
        )
        self.recorder.add_step(
            f"capture:{name}",
            kind="capture",
            screenshot=str(out),
            pixels=[image.width, image.height],
            points=[round(window.width, 1), round(window.height, 1)],
            scale=[round(shot.scale_x, 4), round(shot.scale_y, 4)],
            occlusion_ratio=round(occluded, 4),
        )
        return shot

    # --- templates -------------------------------------------------------
    def stable_shot(self, name: str = "window", attempts: int = 8, interval: float = 0.15) -> Shot:
        """Capture until two consecutive buffers are identical (animations settle)."""
        previous = self.capture(name)
        for _ in range(max(attempts - 1, 0)):
            time.sleep(interval)
            current = self.capture(name)
            if current.image.tobytes() == previous.image.tobytes():
                return current
            previous = current
        return previous

    def save_template(self, name: str, shot: Shot, box_px: Sequence[int]) -> Path:
        x, y, w, h = [int(v) for v in box_px]
        crop = shot.image.crop((x, y, x + w, y + h))
        path = self.template_dir / f"{name}.png"
        crop.save(path)
        return path

    def save_region(self, name: str, shot: Shot, box_px: Sequence[int]) -> Path:
        x, y, w, h = [int(v) for v in box_px]
        path = self.recorder.step_dir(shot.name) / f"{name}.png"
        shot.image.crop((x, y, x + w, y + h)).save(path)
        return path

    def locate_template(
        self,
        template: str | Path,
        shot: Shot | None = None,
        threshold: float = 0.85,
        name: str = "template",
        scales: Iterable[float] = (1.0, 1.25, 1.5, 2.0, 0.75),
    ) -> Match:
        shot = shot or self.capture(name)
        template_path = Path(template)
        if not template_path.is_absolute():
            template_path = self.template_dir / template_path
        if not template_path.suffix:
            template_path = template_path.with_suffix(".png")
        if not template_path.exists():
            raise E2EError(f"template {template_path} does not exist")
        tpl = cv2.imread(str(template_path), cv2.IMREAD_COLOR)
        if tpl is None:
            raise E2EError(f"template {template_path} is not a readable image")
        haystack = cv2.cvtColor(_np(shot.image), cv2.COLOR_RGB2BGR)
        best: tuple[float, tuple[int, int], int, int, float] | None = None
        for factor in scales:
            if factor != 1.0:
                tpl_scaled = cv2.resize(
                    tpl, None, fx=float(factor), fy=float(factor), interpolation=cv2.INTER_AREA
                )
            else:
                tpl_scaled = tpl
            if tpl_scaled.shape[0] > haystack.shape[0] or tpl_scaled.shape[1] > haystack.shape[1]:
                continue
            response = cv2.matchTemplate(haystack, tpl_scaled, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(response)
            if best is None or max_val > best[0]:
                best = (float(max_val), max_loc, tpl_scaled.shape[1], tpl_scaled.shape[0], float(factor))
        if best is None:
            raise E2EError(f"template {template_path.name} is larger than the window capture")
        score, (bx, by), tw, th, factor = best
        center = (bx + tw / 2.0, by + th / 2.0)
        match = Match(
            name=template_path.stem,
            score=score,
            bbox_px=(int(bx), int(by), int(tw), int(th)),
            center_px=center,
            center_window_point=shot.px_to_window_point(*center),
            center_screen_point=shot.px_to_screen_point(*center),
            matched_scale=factor,
            shot=shot,
        )
        self.recorder.add_step(
            f"locate:{template_path.stem}",
            kind="template_match",
            match=match.as_dict(),
            threshold=threshold,
            screenshot=str(shot.path),
        )
        if score < threshold:
            raise AssertionError(
                f"template {template_path.name} scored {score:.3f} < {threshold}: "
                f"see {shot.path}"
            )
        return match

    # --- visual regression ----------------------------------------------
    def assert_visual(
        self,
        name: str,
        shot: Shot | None = None,
        mask_rects: Sequence[Sequence[int]] | None = None,
        max_diff_ratio: float = 0.0,
        threshold: float = 0.1,
        update: bool | None = None,
        note: str | None = None,
    ) -> DiffResult:
        shot = shot or self.capture(name)
        step = self.recorder.step_dir(name)
        actual_path = shot.path
        baseline_path = self.baseline_dir / f"{name}.png"
        update = self.recorder.update_baselines if update is None else update

        if update or not baseline_path.exists():
            shutil.copyfile(actual_path, baseline_path)
            result = DiffResult(
                name=name,
                status="baseline_created",
                diff_ratio=0.0,
                max_diff_ratio=max_diff_ratio,
                ssim=1.0,
                diff_pixels=0,
                total_pixels=shot.image.width * shot.image.height,
                bbox_px=None,
                paths={"actual": str(actual_path), "baseline": str(baseline_path)},
                shot=shot,
            )
            self.recorder.add_step(
                name,
                kind="visual",
                status=result.status,
                note=note,
                metrics=result.__dict__ | {"shot": None, "mask_rects": [list(rect) for rect in (mask_rects or [])]},
                paths=result.paths,
            )
            return result

        baseline = Image.open(baseline_path).convert("RGB")
        size_delta = [shot.image.width - baseline.width, shot.image.height - baseline.height]
        if size_delta != [0, 0]:
            if max(abs(v) for v in size_delta) > 8:
                raise AssertionError(
                    f"{name}: baseline is {baseline.size} but the window captured {shot.image.size}; "
                    "the window size or backing scale changed. Refreeze the window, then rerun with "
                    "E2E_UPDATE_BASELINES=1."
                )
            common = (min(baseline.width, shot.image.width), min(baseline.height, shot.image.height))
            baseline = baseline.crop((0, 0, *common))
            shot = Shot(name=shot.name, image=shot.image.crop((0, 0, *common)), path=shot.path,
                        window=shot.window, scale_x=shot.scale_x, scale_y=shot.scale_y,
                        occlusion=shot.occlusion)
        left = _apply_masks(baseline, mask_rects)
        right = _apply_masks(shot.image.convert("RGB"), mask_rects)
        width, height = left.size
        diff_buffer = [0] * (width * height * 4)
        diff_pixels = pixelmatch(
            list(left.convert("RGBA").tobytes()),
            list(right.convert("RGBA").tobytes()),
            width,
            height,
            diff_buffer,
            threshold=threshold,
            includeAA=False,
            diff_mask=True,
        )
        masked = sum(int(w) * int(h) for _, _, w, h in (mask_rects or []))
        total = max(width * height - masked, 1)
        ratio = diff_pixels / total
        mask = Image.frombytes("RGBA", (width, height), bytes(diff_buffer)).convert("L")
        mask_path = step / "mask.png"
        mask.save(mask_path)
        mask_np = np.asarray(mask) > 0
        overlay = np.asarray(left.convert("RGB")).copy()
        overlay[mask_np] = (255, 0, 0)
        diff_image = Image.fromarray(overlay, mode="RGB")
        diff_path = step / "diff.png"
        diff_image.save(diff_path)
        if actual_path.resolve() != (step / "actual.png").resolve():
            shutil.copyfile(actual_path, step / "actual.png")
        shutil.copyfile(baseline_path, step / "baseline.png")
        bbox = mask.getbbox()
        if bbox:
            draw = ImageDraw.Draw(diff_image)
            draw.rectangle([bbox[0], bbox[1], bbox[2] - 1, bbox[3] - 1], outline=(0, 200, 0), width=2)
            diff_image.save(diff_path)
        ssim = _ssim(left, right)
        result = DiffResult(
            name=name,
            status="match" if ratio <= max_diff_ratio else "mismatch",
            diff_ratio=ratio,
            max_diff_ratio=max_diff_ratio,
            ssim=ssim,
            diff_pixels=diff_pixels,
            total_pixels=total,
            bbox_px=list(bbox) if bbox else None,
            paths={
                "actual": str(actual_path),
                "baseline": str(baseline_path),
                "diff": str(diff_path),
                "mask": str(mask_path),
            },
            shot=shot,
        )
        self.recorder.add_step(
            name,
            kind="visual",
            status=result.status,
            note=note,
            metrics={
                "diff_ratio": round(ratio, 6),
                "max_diff_ratio": max_diff_ratio,
                "diff_pixels": diff_pixels,
                "total_pixels": total,
                "ssim": round(ssim, 6),
                "bbox_px": result.bbox_px,
                "scale": [round(shot.scale_x, 4), round(shot.scale_y, 4)],
                "size_delta_px": size_delta,
                "mask_rects": [list(rect) for rect in (mask_rects or [])],
                "window": shot.window.as_dict(),
            },
            paths=result.paths,
        )
        if not result.passed:
            raise AssertionError(
                f"{name}: {diff_pixels} pixels differ ({ratio:.4%} > {max_diff_ratio:.4%}), "
                f"ssim {ssim:.4f}. Inspect diff={diff_path} actual={actual_path} baseline={baseline_path}"
            )
        return result
