# Process the mask data to filter out the outliers and generate the processed masks

import numpy as np
import json
from tqdm import tqdm
import os
import glob
import cv2
import pickle
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from scipy.spatial import cKDTree

# Several episodes can run on one PC at once, so do not take every core.
FRAME_WORKERS = min(8, os.cpu_count() or 1)
KNN_WORKERS = 2

parser = ArgumentParser()
parser.add_argument(
    "--base_path",
    type=str,
    required=True,
)
parser.add_argument("--case_name", type=str, required=True)
parser.add_argument("--controller_name", type=str, required=True)
args = parser.parse_args()

base_path = args.base_path
case_name = args.case_name
CONTROLLER_NAME = args.controller_name

processed_masks = {}


def exist_dir(dir):
    if not os.path.exists(dir):
        os.makedirs(dir)


EMPTY_HW = None  # (H, W); set in __main__ for absent-mask frames


def read_mask(mask_path):
    # Convert the white mask into binary mask. SAM3.1 only writes masks for frames
    # where the concept was detected (e.g. hand absent in non-interaction frames),
    # so a missing file means "empty mask", not an error.
    mask = cv2.imread(mask_path, cv2.IMREAD_GRAYSCALE)
    if mask is None:
        return np.zeros(EMPTY_HW, dtype=bool)
    return mask > 0


def radius_inliers(points, nb_points=40, radius=0.01):
    # Same rule as Open3D remove_radius_outlier: keep a point when more than nb_points
    # points (itself included) lie strictly within radius.
    if len(points) <= nb_points:
        return np.zeros(len(points), dtype=bool)
    distances, _ = cKDTree(points).query(
        points, k=[nb_points + 1], distance_upper_bound=radius, workers=KNN_WORKERS
    )
    return np.isfinite(distances[:, 0])


def process_pcd_mask(frame_idx, pcd_path, mask_path, mask_info, num_cam):
    with np.load(f"{pcd_path}/{frame_idx}.npz") as data:
        points = data["points"]
        masks = data["masks"]

    result = {i: {} for i in range(num_cam)}
    for name in ("object", "controller"):
        pixel_masks = []
        for i in range(num_cam):
            ids = mask_info[i][name]
            mask = np.zeros_like(masks[i])
            for idx in [ids] if name == "object" else ids:
                mask |= read_mask(f"{mask_path}/{i}/{idx}/{frame_idx}.png")
            pixel_masks.append(masks[i] & mask)
        # Filter all cameras together, then give every point's verdict back to its own pixel.
        keep = radius_inliers(
            np.concatenate([points[i][pixel_masks[i]] for i in range(num_cam)])
        )
        offset = 0
        for i, mask in enumerate(pixel_masks):
            count = int(mask.sum())
            mask[mask] = keep[offset:offset + count]
            offset += count
            result[i][name] = mask
    return result


if __name__ == "__main__":
    pcd_path = f"{base_path}/{case_name}/pcd"
    mask_path = f"{base_path}/{case_name}/mask"

    num_cam = len(glob.glob(f"{mask_path}/mask_info_*.json"))
    frame_num = len(glob.glob(f"{pcd_path}/*.npz"))
    EMPTY_HW = tuple(np.load(f"{pcd_path}/0.npz")["masks"].shape[1:])  # (H, W)
    # Load the mask metadata
    mask_info = {}
    for i in range(num_cam):
        with open(f"{base_path}/{case_name}/mask/mask_info_{i}.json", "r") as f:
            data = json.load(f)
        mask_info[i] = {}
        for key, value in data.items():
            if value != CONTROLLER_NAME:
                if "object" in mask_info[i]:
                    # TODO: Handle the case when there are multiple objects
                    import pdb
                    pdb.set_trace()
                mask_info[i]["object"] = int(key)
            if value == CONTROLLER_NAME:
                if "controller" in mask_info[i]:
                    mask_info[i]["controller"].append(int(key))
                else:
                    mask_info[i]["controller"] = [int(key)]
        # cameras where the controller (hand) was never segmented (e.g. it faces
        # away in that view) have no controller mask -> empty list, not missing key
        mask_info[i].setdefault("controller", [])

    # Frames are independent; the results come back in frame order.
    with ThreadPoolExecutor(FRAME_WORKERS) as pool:
        results = pool.map(
            lambda i: process_pcd_mask(i, pcd_path, mask_path, mask_info, num_cam),
            range(frame_num),
        )
        for i, result in enumerate(tqdm(results, total=frame_num)):
            processed_masks[i] = result

    # Save the processed masks considering both depth filter, semantic filter and outlier filter
    with open(f"{base_path}/{case_name}/mask/processed_masks.pkl", "wb") as f:
        pickle.dump(processed_masks, f)

    # Deprecated for now
    # # Generate the videos with for masked objects and controllers
    # exist_dir(f"{base_path}/{case_name}/temp_mask")
    # for i in range(num_cam):
    #     exist_dir(f"{base_path}/{case_name}/temp_mask/{i}")
    #     exist_dir(f"{base_path}/{case_name}/temp_mask/{i}/object")
    #     exist_dir(f"{base_path}/{case_name}/temp_mask/{i}/controller")
    #     object_idx = mask_info[i]["object"]
    #     for frame_idx in range(frame_num):
    #         object_mask = read_mask(f"{mask_path}/{i}/{object_idx}/{frame_idx}.png")
    #         img = cv2.imread(f"{base_path}/{case_name}/color/{i}/{frame_idx}.png")
    #         masked_object_img = cv2.bitwise_and(
    #             img, img, mask=object_mask.astype(np.uint8) * 255
    #         )
    #         cv2.imwrite(
    #             f"{base_path}/{case_name}/temp_mask/{i}/object/{frame_idx}.png",
    #             masked_object_img,
    #         )

    #         controller_mask = np.zeros_like(object_mask)
    #         for controller_idx in mask_info[i]["controller"]:
    #             mask = read_mask(f"{mask_path}/{i}/{controller_idx}/{frame_idx}.png")
    #             controller_mask = np.logical_or(controller_mask, mask)
    #         masked_controller_img = cv2.bitwise_and(
    #             img, img, mask=controller_mask.astype(np.uint8) * 255
    #         )
    #         cv2.imwrite(
    #             f"{base_path}/{case_name}/temp_mask/{i}/controller/{frame_idx}.png",
    #             masked_controller_img,
    #         )

    #     os.system(
    #         f"ffmpeg -r 30 -start_number 0 -f image2 -i {base_path}/{case_name}/temp_mask/{i}/object/%d.png -vcodec libx264 -crf 0  -pix_fmt yuv420p {base_path}/{case_name}/temp_mask/object_{i}.mp4"
    #     )
    #     os.system(
    #         f"ffmpeg -r 30 -start_number 0 -f image2 -i {base_path}/{case_name}/temp_mask/{i}/controller/%d.png -vcodec libx264 -crf 0  -pix_fmt yuv420p {base_path}/{case_name}/temp_mask/controller_{i}.mp4"
    #     )
