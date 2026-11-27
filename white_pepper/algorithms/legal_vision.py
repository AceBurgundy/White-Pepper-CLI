"""Deterministic two-pass legal paper computer vision stitcher.

Stitches two Letter-clamped scans (top upright pass and bottom upside-down pass)
into a single high-fidelity, zero-gradient long document supporting both
Philippine Legal / Folio (8.50" x 13.00") and US Legal (8.50" x 14.00").
"""

# DPI = Dots Per Inch
# PDF = Portable Document Format
# BGR = Blue Green Red
# RGB = Red Green Blue
# ANSI = American National Standards Institute
# NCC = Normalized Cross Correlation

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import cv2
import numpy as np
from PIL import Image

from white_pepper.algorithms.geometry import (
    millimeters_to_pixels,
)

# Standard ANSI and Philippine Folio paper dimensions in inches
LEGAL_PAPER_WIDTH_INCHES: float = 8.50
LEGAL_PAPER_HEIGHT_INCHES: float = 14.00
FOLIO_PAPER_HEIGHT_INCHES: float = 13.00
LETTER_PAPER_HEIGHT_INCHES: float = 11.00
OVERLAP_REGION_HEIGHT_INCHES: float = LETTER_PAPER_HEIGHT_INCHES - (
    LEGAL_PAPER_HEIGHT_INCHES - LETTER_PAPER_HEIGHT_INCHES
)  # 11.00 - 3.00 = 8.00 inches


@dataclass(frozen=True)
class LegalStitchResult:
    """Immutable data contract encapsulating two-pass legal stitching results.

    Attributes
    ----------
    stitched_bgr_image : np.ndarray
        Final stitched composite BGR image representing the reconstructed long document.
    horizontal_offset_pixels : float
        Detected horizontal placement shift between pass 1 and pass 2 in pixels.
    vertical_offset_pixels : float
        Detected vertical shift relative to the nominal 8.00-inch US Legal overlap in pixels.
    correlation_confidence : float
        Registration confidence score between 0.0 and 1.0.
    seam_vertical_coordinate_pixels : int
        Vertical pixel index in Pass 1 where the two passes were conjoined.
    resolution_dpi : int
        Optical resolution in dots per inch.
    """

    stitched_bgr_image: np.ndarray
    horizontal_offset_pixels: float
    vertical_offset_pixels: float
    correlation_confidence: float
    seam_vertical_coordinate_pixels: int
    resolution_dpi: int


def calculate_legal_dimensions_pixels(resolution_dpi: int) -> Tuple[int, int]:
    """Calculate standard US Legal document dimensions in pixels for a given DPI.

    Parameters
    ----------
    resolution_dpi : int
        Optical resolution in dots per inch.

    Returns
    -------
    Tuple[int, int]
        Tuple of (width_pixels, height_pixels).
    """
    width_pixels: int = round(LEGAL_PAPER_WIDTH_INCHES * float(resolution_dpi))
    height_pixels: int = round(LEGAL_PAPER_HEIGHT_INCHES * float(resolution_dpi))
    return width_pixels, height_pixels


def build_foreground_feature_map(bgr_image: np.ndarray) -> np.ndarray:
    """Construct a float32 foreground ink and gradient energy map for template registration.

    Parameters
    ----------
    bgr_image : np.ndarray
        Input 3-channel BGR image array.

    Returns
    -------
    np.ndarray
        Single-channel float32 feature map emphasizing dark ink and structural edges.
    """
    grayscale_layer: np.ndarray = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2GRAY)
    inverted_ink: np.ndarray = cv2.subtract(255, grayscale_layer).astype(np.float32)
    median_background: float = float(np.median(inverted_ink))
    cleaned_ink: np.ndarray = np.maximum(0.0, inverted_ink - (median_background + 8.0))

    gradient_horizontal: np.ndarray = cv2.Sobel(grayscale_layer, cv2.CV_32F, 1, 0, ksize=3)
    gradient_vertical: np.ndarray = cv2.Sobel(grayscale_layer, cv2.CV_32F, 0, 1, ksize=3)
    gradient_magnitude: np.ndarray = cv2.magnitude(gradient_horizontal, gradient_vertical)

    combined_feature: np.ndarray = (cleaned_ink * 0.65) + (gradient_magnitude * 0.35)
    return combined_feature


def register_overlap_multi_strip(
    pass1_feature_map: np.ndarray,
    pass2_feature_map: np.ndarray,
    resolution_dpi: int,
    nominal_overlap_pixels: int,
) -> Tuple[int, float, float]:
    """Estimate exact overlap height and horizontal shift between Pass 1 and upright Pass 2.

    Searches multiple high-contrast horizontal template strips extracted from the lower
    portion of Pass 1 across the upper portion of upright Pass 2 using Normalized Cross
    Correlation (NCC). Automatically handles US Legal (14.0"), Philippine Folio (13.0"),
    and arbitrary placement drift without restricting to a narrow shift clamp.

    Parameters
    ----------
    pass1_feature_map : np.ndarray
        Foreground feature map of upright Pass 1.
    pass2_feature_map : np.ndarray
        Foreground feature map of 180-degree-rotated upright Pass 2.
    resolution_dpi : int
        Optical scan resolution in dots per inch.
    nominal_overlap_pixels : int
        Default theoretical overlap height in pixels (8.00 inches at ``resolution_dpi``).

    Returns
    -------
    Tuple[int, float, float]
        Tuple of ``(detected_overlap_pixels, horizontal_offset_pixels, best_confidence)``.
    """
    pass1_height: int = int(pass1_feature_map.shape[0])
    pass2_height: int = int(pass2_feature_map.shape[0])
    common_width: int = int(min(pass1_feature_map.shape[1], pass2_feature_map.shape[1]))

    working_dpi_target: float = 100.0
    scale_factor: float = min(1.0, working_dpi_target / max(1.0, float(resolution_dpi)))

    coarse_pass1: np.ndarray
    coarse_pass2: np.ndarray
    if scale_factor < 0.99:
        coarse_width: int = max(32, int(round(float(common_width) * scale_factor)))
        coarse_height1: int = max(32, int(round(float(pass1_height) * scale_factor)))
        coarse_height2: int = max(32, int(round(float(pass2_height) * scale_factor)))
        coarse_pass1 = cv2.resize(
            pass1_feature_map[:, :common_width],
            (coarse_width, coarse_height1),
            interpolation=cv2.INTER_AREA,
        )
        coarse_pass2 = cv2.resize(
            pass2_feature_map[:, :common_width],
            (coarse_width, coarse_height2),
            interpolation=cv2.INTER_AREA,
        )
    else:
        scale_factor = 1.0
        coarse_pass1 = pass1_feature_map[:, :common_width]
        coarse_pass2 = pass2_feature_map[:, :common_width]

    coarse_dpi: float = float(resolution_dpi) * scale_factor
    coarse_height_pass1: int = int(coarse_pass1.shape[0])
    coarse_height_pass2: int = int(coarse_pass2.shape[0])
    coarse_common_width: int = int(coarse_pass1.shape[1])

    strip_height_coarse: int = max(24, int(round(1.40 * coarse_dpi)))
    strip_step_coarse: int = max(12, int(round(0.45 * coarse_dpi)))
    horizontal_margin_coarse: int = max(6, int(round(0.35 * coarse_dpi)))

    if coarse_common_width <= (2 * horizontal_margin_coarse + 16):
        horizontal_margin_coarse = max(1, coarse_common_width // 10)

    search_zone_start_pass1: int = max(
        0,
        coarse_height_pass1 - int(round(7.50 * coarse_dpi)),
    )
    search_zone_end_pass1: int = max(
        search_zone_start_pass1 + strip_height_coarse + 1,
        coarse_height_pass1 - int(round(0.20 * coarse_dpi)),
    )

    candidate_strips: list[Tuple[float, int]] = []
    candidate_top_row: int = search_zone_start_pass1
    while candidate_top_row + strip_height_coarse <= search_zone_end_pass1:
        strip_patch: np.ndarray = coarse_pass1[
            candidate_top_row : candidate_top_row + strip_height_coarse,
            horizontal_margin_coarse : coarse_common_width - horizontal_margin_coarse,
        ]
        strip_standard_deviation: float = float(np.std(strip_patch))
        if strip_standard_deviation > 1.5:
            candidate_strips.append((strip_standard_deviation, candidate_top_row))
        candidate_top_row += strip_step_coarse

    candidate_strips.sort(key=lambda entry: entry[0], reverse=True)
    selected_strips: list[Tuple[float, int]] = candidate_strips[:6]

    minimum_plausible_overlap_coarse: int = max(
        strip_height_coarse,
        int(round(4.50 * coarse_dpi)),
    )
    maximum_plausible_overlap_coarse: int = min(
        coarse_height_pass1 + coarse_height_pass2 - int(round(0.50 * coarse_dpi)),
        int(round(10.80 * coarse_dpi)),
    )

    strip_votes: list[Tuple[float, int, int, int]] = []
    for strip_energy, strip_top_pass1 in selected_strips:
        template_strip: np.ndarray = coarse_pass1[
            strip_top_pass1 : strip_top_pass1 + strip_height_coarse,
            horizontal_margin_coarse : coarse_common_width - horizontal_margin_coarse,
        ]
        correlation_matrix: np.ndarray = cv2.matchTemplate(
            coarse_pass2,
            template_strip,
            cv2.TM_CCOEFF_NORMED,
        )

        valid_match_found: bool = False
        best_strip_score: float = -1.0
        best_strip_overlap_coarse: int = int(round(float(nominal_overlap_pixels) * scale_factor))
        best_strip_horizontal_shift_coarse: int = 0

        row_count_corr: int = int(correlation_matrix.shape[0])
        col_count_corr: int = int(correlation_matrix.shape[1])

        for match_row_pass2 in range(row_count_corr):
            implied_overlap_coarse: int = match_row_pass2 + (coarse_height_pass1 - strip_top_pass1)
            if (
                implied_overlap_coarse < minimum_plausible_overlap_coarse
                or implied_overlap_coarse > maximum_plausible_overlap_coarse
            ):
                continue
            row_scores: np.ndarray = correlation_matrix[match_row_pass2, :]
            best_col_index: int = int(np.argmax(row_scores))
            row_max_score: float = float(row_scores[best_col_index])
            if row_max_score > best_strip_score:
                best_strip_score = row_max_score
                best_strip_overlap_coarse = implied_overlap_coarse
                best_strip_horizontal_shift_coarse = best_col_index - horizontal_margin_coarse
                valid_match_found = True

        if valid_match_found and best_strip_score >= 0.35 and col_count_corr > 0 and strip_energy > 0.0:
            strip_votes.append(
                (
                    best_strip_score,
                    best_strip_overlap_coarse,
                    best_strip_horizontal_shift_coarse,
                    strip_top_pass1,
                )
            )

    if not strip_votes:
        return nominal_overlap_pixels, 0.0, 0.0

    # Cluster votes within +-6 coarse pixels of each candidate's implied overlap
    best_cluster_weight: float = -1.0
    best_cluster_overlap_coarse: float = float(nominal_overlap_pixels) * scale_factor
    best_cluster_horizontal_coarse: float = 0.0
    best_cluster_peak_score: float = 0.0
    anchor_strip_top_coarse: int = strip_votes[0][3]

    for candidate_vote in strip_votes:
        center_overlap: int = candidate_vote[1]
        cluster_weight: float = 0.0
        weighted_overlap_sum: float = 0.0
        weighted_horizontal_sum: float = 0.0
        cluster_max_score: float = 0.0
        best_anchor_for_cluster: int = candidate_vote[3]
        best_anchor_score: float = -1.0

        for member_vote in strip_votes:
            member_score: float = member_vote[0]
            member_overlap: int = member_vote[1]
            member_horizontal: int = member_vote[2]
            if abs(member_overlap - center_overlap) <= max(4, int(round(0.12 * coarse_dpi))):
                cluster_weight += member_score
                weighted_overlap_sum += member_score * float(member_overlap)
                weighted_horizontal_sum += member_score * float(member_horizontal)
                if member_score > cluster_max_score:
                    cluster_max_score = member_score
                if member_score > best_anchor_score:
                    best_anchor_score = member_score
                    best_anchor_for_cluster = member_vote[3]

        if cluster_weight > best_cluster_weight:
            best_cluster_weight = cluster_weight
            best_cluster_overlap_coarse = weighted_overlap_sum / max(1e-6, cluster_weight)
            best_cluster_horizontal_coarse = weighted_horizontal_sum / max(1e-6, cluster_weight)
            best_cluster_peak_score = cluster_max_score
            anchor_strip_top_coarse = best_anchor_for_cluster

    estimated_overlap_pixels: int = int(round(best_cluster_overlap_coarse / scale_factor))
    estimated_horizontal_pixels: float = float(best_cluster_horizontal_coarse / scale_factor)

    # Full-resolution refinement around the coarse consensus
    if scale_factor < 0.99:
        full_strip_top_pass1: int = max(
            0,
            min(
                pass1_height - 32,
                int(round(float(anchor_strip_top_coarse) / scale_factor)),
            ),
        )
        full_strip_height: int = max(
            32,
            min(
                pass1_height - full_strip_top_pass1,
                int(round(1.40 * float(resolution_dpi))),
            ),
        )
        full_horizontal_margin: int = max(
            12,
            min(common_width // 6, int(round(0.35 * float(resolution_dpi)))),
        )
        expected_match_row_pass2: int = estimated_overlap_pixels - (
            pass1_height - full_strip_top_pass1
        )
        vertical_refine_radius: int = max(12, int(round(0.18 * float(resolution_dpi))))

        search_row_start: int = max(0, expected_match_row_pass2 - vertical_refine_radius)
        search_row_end: int = min(
            pass2_height,
            expected_match_row_pass2 + full_strip_height + vertical_refine_radius,
        )

        if (
            search_row_end - search_row_start > full_strip_height + 2
            and common_width > 2 * full_horizontal_margin + 16
        ):
            full_template: np.ndarray = pass1_feature_map[
                full_strip_top_pass1 : full_strip_top_pass1 + full_strip_height,
                full_horizontal_margin : common_width - full_horizontal_margin,
            ]
            full_search_window: np.ndarray = pass2_feature_map[
                search_row_start:search_row_end,
                :common_width,
            ]
            fine_correlation: np.ndarray = cv2.matchTemplate(
                full_search_window,
                full_template,
                cv2.TM_CCOEFF_NORMED,
            )
            _, fine_max_score, _, fine_max_location = cv2.minMaxLoc(fine_correlation)
            if float(fine_max_score) >= 0.30:
                refined_match_row_pass2: int = search_row_start + int(fine_max_location[1])
                estimated_overlap_pixels = refined_match_row_pass2 + (
                    pass1_height - full_strip_top_pass1
                )
                estimated_horizontal_pixels = float(
                    int(fine_max_location[0]) - full_horizontal_margin
                )
                best_cluster_peak_score = max(best_cluster_peak_score, float(fine_max_score))

    return estimated_overlap_pixels, estimated_horizontal_pixels, best_cluster_peak_score


def select_optimal_seam_row_in_pass1(
    pass1_aligned: np.ndarray,
    pass2_aligned: np.ndarray,
    pass1_feature_map: np.ndarray,
    detected_overlap_pixels: int,
    resolution_dpi: int,
) -> int:
    """Choose the lowest-artifact horizontal seam line inside the lower overlap zone of Pass 1.

    Avoids slicing directly through text characters or keeping bottom platen-edge shadow
    by picking the quietest, lowest-difference row in the last 1.25 inches of Pass 1.

    Parameters
    ----------
    pass1_aligned : np.ndarray
        Width-aligned upright Pass 1 BGR image.
    pass2_aligned : np.ndarray
        Width-aligned upright Pass 2 BGR image (already horizontally registered).
    pass1_feature_map : np.ndarray
        Foreground ink/gradient energy map of Pass 1.
    detected_overlap_pixels : int
        True vertical overlap in pixels between Pass 1 and upright Pass 2.
    resolution_dpi : int
        Optical scan resolution in dots per inch.

    Returns
    -------
    int
        Optimal vertical row index in Pass 1 at which to transition to Pass 2.
    """
    pass1_height: int = int(pass1_aligned.shape[0])
    pass2_height: int = int(pass2_aligned.shape[0])

    bottom_edge_margin: int = max(4, int(round(0.08 * float(resolution_dpi))))
    search_window_height: int = max(20, int(round(1.20 * float(resolution_dpi))))

    candidate_end_pass1: int = max(1, pass1_height - bottom_edge_margin)
    candidate_start_pass1: int = max(
        max(1, pass1_height - detected_overlap_pixels + bottom_edge_margin),
        candidate_end_pass1 - search_window_height,
    )

    if candidate_start_pass1 >= candidate_end_pass1:
        return pass1_height

    best_seam_row_pass1: int = pass1_height
    best_seam_cost: float = float("inf")

    for candidate_row_pass1 in range(candidate_start_pass1, candidate_end_pass1 + 1):
        corresponding_row_pass2: int = candidate_row_pass1 - (
            pass1_height - detected_overlap_pixels
        )
        if corresponding_row_pass2 < 1 or corresponding_row_pass2 >= pass2_height - 1:
            continue

        ink_energy_cost: float = float(np.mean(pass1_feature_map[candidate_row_pass1, :]))
        row_diff_cost: float = float(
            np.mean(
                cv2.absdiff(
                    pass1_aligned[candidate_row_pass1, :],
                    pass2_aligned[corresponding_row_pass2, :],
                )
            )
        )
        # Mild preference for cutting closer to the bottom of Pass 1 when whitespace is equally clean
        distance_from_bottom_penalty: float = (
            float(candidate_end_pass1 - candidate_row_pass1) / float(max(1, search_window_height))
        ) * 0.5
        total_row_cost: float = (ink_energy_cost * 1.5) + row_diff_cost + distance_from_bottom_penalty

        if total_row_cost < best_seam_cost:
            best_seam_cost = total_row_cost
            best_seam_row_pass1 = candidate_row_pass1

    return best_seam_row_pass1


def stitch_legal_two_pass(
    pass1_top_bgr_image: np.ndarray,
    pass2_bottom_upside_down_bgr_image: np.ndarray,
    resolution_dpi: int = 300,
    enable_phase_correlation: bool = True,
    correlation_threshold: float = 0.35,
) -> LegalStitchResult:
    """Stitch top upright and bottom upside-down Letter scans into a seamless long document.

    Automatically detects the true content overlap between Pass 1 and rotated Pass 2,
    supporting both Philippine Legal / Folio (8.50" x 13.00") and US Legal (8.50" x 14.00")
    as well as arbitrary manual placement drift without duplicating bottom content.

    Parameters
    ----------
    pass1_top_bgr_image : np.ndarray
        BGR image of the top scan (paper upright, clamped to Letter 8.50" x 11.00").
    pass2_bottom_upside_down_bgr_image : np.ndarray
        BGR image of the bottom scan (paper upside-down, clamped to Letter 8.50" x 11.00").
    resolution_dpi : int, optional
        Optical resolution in dots per inch, by default 300.
    enable_phase_correlation : bool, optional
        Whether to perform content-based multi-strip registration, by default True.
    correlation_threshold : float, optional
        Minimum registration confidence required to accept content alignment,
        by default 0.35.

    Returns
    -------
    LegalStitchResult
        Result contract containing composite image, offsets, and seam details.

    Raises
    ------
    ValueError
        If input images are empty or have invalid dimensions.
    """
    if pass1_top_bgr_image is None or pass1_top_bgr_image.size == 0:
        raise ValueError("Pass 1 top image cannot be None or empty.")
    if pass2_bottom_upside_down_bgr_image is None or pass2_bottom_upside_down_bgr_image.size == 0:
        raise ValueError("Pass 2 bottom image cannot be None or empty.")

    pass1_height_pixels: int = int(pass1_top_bgr_image.shape[0])
    pass1_width_pixels: int = int(pass1_top_bgr_image.shape[1])

    # Step 1: Rotate Pass 2 by 180 degrees to restore upright orientation
    pass2_upright_bgr_image: np.ndarray = cv2.rotate(
        pass2_bottom_upside_down_bgr_image, cv2.ROTATE_180
    )
    pass2_height_pixels: int = int(pass2_upright_bgr_image.shape[0])
    pass2_width_pixels: int = int(pass2_upright_bgr_image.shape[1])

    common_width_pixels: int = min(pass1_width_pixels, pass2_width_pixels)
    pass1_aligned: np.ndarray = pass1_top_bgr_image[:, :common_width_pixels]
    pass2_aligned: np.ndarray = pass2_upright_bgr_image[:, :common_width_pixels]

    # Nominal overlap for a 14.00" US Legal document given actual scan heights
    target_us_legal_width, target_us_legal_height = calculate_legal_dimensions_pixels(resolution_dpi)
    nominal_overlap_pixels: int = max(
        1,
        min(
            pass1_height_pixels,
            pass2_height_pixels,
            (pass1_height_pixels + pass2_height_pixels) - target_us_legal_height,
        ),
    )

    detected_overlap_pixels: int = nominal_overlap_pixels
    horizontal_offset_pixels: float = 0.0
    vertical_offset_pixels: float = 0.0
    correlation_confidence: float = 0.0
    pass1_feature_map: Optional[np.ndarray] = None

    # Step 2: Content-based multi-strip overlap registration
    if enable_phase_correlation and nominal_overlap_pixels > 50:
        pass1_feature_map = build_foreground_feature_map(pass1_aligned)
        pass2_feature_map: np.ndarray = build_foreground_feature_map(pass2_aligned)

        candidate_overlap, candidate_horizontal, candidate_confidence = register_overlap_multi_strip(
            pass1_feature_map=pass1_feature_map,
            pass2_feature_map=pass2_feature_map,
            resolution_dpi=resolution_dpi,
            nominal_overlap_pixels=nominal_overlap_pixels,
        )

        if candidate_confidence >= correlation_threshold:
            detected_overlap_pixels = candidate_overlap
            horizontal_offset_pixels = candidate_horizontal
            vertical_offset_pixels = float(detected_overlap_pixels - nominal_overlap_pixels)
            correlation_confidence = candidate_confidence

    # Apply horizontal translation to Pass 2 before seam selection if detected
    pass2_registered: np.ndarray = pass2_aligned
    if abs(horizontal_offset_pixels) >= 1.0:
        translation_matrix: np.ndarray = np.array(
            [[1.0, 0.0, -horizontal_offset_pixels], [0.0, 1.0, 0.0]], dtype=np.float32
        )
        pass2_registered = cv2.warpAffine(
            pass2_aligned,
            translation_matrix,
            (pass2_aligned.shape[1], pass2_aligned.shape[0]),
            borderMode=cv2.BORDER_REPLICATE,
        )

    # Step 3: Optimal low-energy seam cutting and concatenation
    seam_row_pass1: int = pass1_height_pixels
    if pass1_feature_map is not None and correlation_confidence >= correlation_threshold:
        seam_row_pass1 = select_optimal_seam_row_in_pass1(
            pass1_aligned=pass1_aligned,
            pass2_aligned=pass2_registered,
            pass1_feature_map=pass1_feature_map,
            detected_overlap_pixels=detected_overlap_pixels,
            resolution_dpi=resolution_dpi,
        )

    seam_row_pass2: int = seam_row_pass1 - (pass1_height_pixels - detected_overlap_pixels)
    seam_row_pass2 = max(0, min(seam_row_pass2, pass2_height_pixels - 1))

    top_section_bgr: np.ndarray = pass1_aligned[:seam_row_pass1, :]
    tail_slice_bgr: np.ndarray = pass2_registered[seam_row_pass2:, :]
    stitched_composite_bgr: np.ndarray = np.vstack([top_section_bgr, tail_slice_bgr])

    # Step 4: Snap height to nearest standard long paper size (13.0" Folio or 14.0" US Legal)
    # when within +-0.25", otherwise preserve the exact content-reconstructed document height.
    current_composite_height: int = int(stitched_composite_bgr.shape[0])
    current_composite_width: int = int(stitched_composite_bgr.shape[1])

    target_folio_height: int = round(FOLIO_PAPER_HEIGHT_INCHES * float(resolution_dpi))
    snap_tolerance_pixels: int = round(0.25 * float(resolution_dpi))

    target_output_height: int = current_composite_height
    if abs(current_composite_height - target_folio_height) <= snap_tolerance_pixels:
        target_output_height = target_folio_height
    elif abs(current_composite_height - target_us_legal_height) <= snap_tolerance_pixels:
        target_output_height = target_us_legal_height
    elif correlation_confidence < correlation_threshold:
        target_output_height = target_us_legal_height

    if current_composite_height > target_output_height:
        stitched_composite_bgr = stitched_composite_bgr[:target_output_height, :]
    elif current_composite_height < target_output_height:
        vertical_padding_needed: int = target_output_height - current_composite_height
        bottom_padding: np.ndarray = np.full(
            (vertical_padding_needed, current_composite_width, 3), 255, dtype=np.uint8
        )
        stitched_composite_bgr = np.vstack([stitched_composite_bgr, bottom_padding])

    if stitched_composite_bgr.shape[1] != target_us_legal_width:
        stitched_composite_bgr = cv2.resize(
            stitched_composite_bgr,
            (target_us_legal_width, int(stitched_composite_bgr.shape[0])),
            interpolation=cv2.INTER_LANCZOS4,
        )

    return LegalStitchResult(
        stitched_bgr_image=stitched_composite_bgr,
        horizontal_offset_pixels=horizontal_offset_pixels,
        vertical_offset_pixels=vertical_offset_pixels,
        correlation_confidence=correlation_confidence,
        seam_vertical_coordinate_pixels=seam_row_pass1,
        resolution_dpi=resolution_dpi,
    )


def save_legal_stitch_result_to_pdf(
    stitch_result: LegalStitchResult,
    target_pdf_path: Path,
) -> Path:
    """Save the stitched legal document to a high-resolution PDF with 1:1 scaling.

    Parameters
    ----------
    stitch_result : LegalStitchResult
        Result containing the stitched composite BGR image.
    target_pdf_path : Path
        Destination path for the resulting PDF.

    Returns
    -------
    Path
        Destination path to the saved PDF file.
    """
    rgb_composite: np.ndarray = cv2.cvtColor(
        stitch_result.stitched_bgr_image, cv2.COLOR_BGR2RGB
    )
    pil_image: Image.Image = Image.fromarray(rgb_composite)

    target_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pil_image.save(
        target_pdf_path,
        "PDF",
        resolution=float(stitch_result.resolution_dpi),
    )
    return target_pdf_path
