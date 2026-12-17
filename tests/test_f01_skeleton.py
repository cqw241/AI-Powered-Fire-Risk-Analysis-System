import os

import fire_safety.ui as ui
from fire_safety.settings import Settings
from fire_safety.ui import _render_top_banner_html, build_app, render_loading_html


def test_f01_builds_gradio_app() -> None:
    app = build_app()

    assert app is not None


def test_launch_app_adds_localhost_to_proxy_bypass(monkeypatch) -> None:
    """The Gradio startup self-check must not be sent through a local proxy."""

    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    class FakeApp:
        def launch(self, **kwargs):
            return None

    monkeypatch.setattr(ui, "build_app", lambda settings: FakeApp())

    ui.launch_app(Settings())

    assert "127.0.0.1" in os.environ.get("NO_PROXY", "")
    assert "localhost" in os.environ.get("NO_PROXY", "")
    assert "127.0.0.1" in os.environ.get("no_proxy", "")
    assert "localhost" in os.environ.get("no_proxy", "")


def test_loading_state_follows_real_events() -> None:
    from fire_safety.events import RunEvent
    loading = render_loading_html(RunEvent("test", 1, None, "request_started", 15000))
    assert "等待响应" in loading
    assert "正在匹配法规" not in loading
    assert "animation-delay" not in loading


def test_top_banner_renders_the_branding_asset() -> None:
    banner = _render_top_banner_html()

    assert 'class="frs-top-banner"' in banner
    assert 'alt="广州大学智慧消防大模型：多模态感知、风险识别、法规关联、辅助研判"' in banner
    assert "data:image/png;base64," in banner


def test_upload_change_clears_previous_analysis_outputs() -> None:
    app = build_app()

    components = {component_id: component for component_id, component in app.blocks.items()}
    image_input_id = next(
        component_id
        for component_id, component in components.items()
        if getattr(component, "label", None) == "上传消防场景图片"
    )
    annotated_output_id = next(
        component_id
        for component_id, component in components.items()
        if getattr(component, "label", None) == "风险标注结果"
    )
    result_area_id = next(
        component_id
        for component_id, component in components.items()
        if getattr(component, "elem_id", None) == "result_area"
    )

    upload_events = [
        dependency
        for dependency in app.config["dependencies"]
        if (image_input_id, "change") in dependency.get("targets", [])
    ]

    assert len(upload_events) == 1
    assert upload_events[0]["outputs"] == [annotated_output_id, result_area_id]


def test_analysis_controls_source_image_scan_animation() -> None:
    app = build_app()

    source_image = next(
        component
        for component in app.blocks.values()
        if getattr(component, "elem_id", None) == "source_image"
    )
    dependencies = app.config["dependencies"]
    scan_start = [
        dependency
        for dependency in dependencies
        if 'classList.add("frs-scanning")' in (dependency.get("js") or "")
    ]
    scan_stops = [
        dependency
        for dependency in dependencies
        if 'classList.remove("frs-scanning")' in (dependency.get("js") or "")
    ]

    assert source_image.label == "上传消防场景图片"
    assert len(scan_start) == 1
    assert len(scan_stops) == 2
