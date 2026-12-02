"""Model requests and output schemas shared by the two private video runtimes."""

from typing import Literal

from pydantic import model_validator

from ..contracts import ProviderRequest

VIDEO_CODEX_MODEL = "gpt-6-astra"
VIDEO_CODEX_HANDOFF = "video_codex_handoff"
VIDEO_CONTRACTS = frozenset({
    "video_plan_v1", "video_episode_v1", "video_review_v1", "video_visual_review_v1",
    "video_screen_fix_v1", "video_script_fix_v1", "video_shorts_v1", "video_thumbnail_v1",
})


class VideoModelRequest(ProviderRequest):
    output_contract: Literal[ProviderRequest.model_fields["output_contract"].annotation.__args__ +
                             ("video_thumbnail_v1",)] = "agent_decision"

    @model_validator(mode="after")
    def scoped_output(self):
        if self.output_contract != "video_thumbnail_v1":
            return super().scoped_output()
        if (not self.request_id.startswith("video-") or self.web_search or self.session is not None
                or self.brief_deadline_unix is not None):
            raise ValueError("Thumbnail output requires a tool-free video request")
        return self


def video_output_schema(contract):
    from ..video.contracts import VideoPlan, VideoReview, VisualReview
    from ..video.episode import EpisodePlan, ScreenFix, ScriptFix
    from ..video.shorts import ShortsPlan
    from ..video.thumbnail import ThumbnailDesign

    return {
        "video_plan_v1": (VideoPlan, "Video plan", "영상 대본 작성 완료"),
        "video_episode_v1": (EpisodePlan, "Video episode", "영상 장면 구성 완료"),
        "video_review_v1": (VideoReview, "Video adaptation review", "영상 각색 검토 완료"),
        "video_visual_review_v1": (VisualReview, "Video visual review", "영상 화면 검수 완료"),
        "video_screen_fix_v1": (ScreenFix, "Video screen fix", "영상 화면 수정 완료"),
        "video_script_fix_v1": (ScriptFix, "Video script revision", "영상 대본 부분 수정 완료"),
        "video_shorts_v1": (ShortsPlan, "Video Shorts cut", "쇼츠 대본 작성 완료"),
        "video_thumbnail_v1": (ThumbnailDesign, "Video thumbnail", "썸네일 구성 완료"),
    }[contract]
