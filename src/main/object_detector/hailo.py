import atexit
import os
from contextlib import ExitStack

import cv2
from hailo_platform import (
    ConfigureParams, FormatType, HEF, HailoRTException, HailoSchedulingAlgorithm,
    HailoStreamInterface, InferVStreams, InputVStreamParams, OutputVStreamParams, VDevice,
)

from lib import config
from lib.log import log


COCO_NAMES = (
    'person', 'bicycle', 'car', 'motorcycle', 'airplane', 'bus', 'train', 'truck', 'boat',
    'traffic light', 'fire hydrant', 'stop sign', 'parking meter', 'bench', 'bird',
    'cat', 'dog', 'horse', 'sheep', 'cow', 'elephant', 'bear', 'zebra', 'giraffe',
    'backpack', 'umbrella', 'handbag', 'tie', 'suitcase', 'frisbee', 'skis', 'snowboard',
    'sports ball', 'kite', 'baseball bat', 'baseball glove', 'skateboard', 'surfboard',
    'tennis racket', 'bottle', 'wine glass', 'cup', 'fork', 'knife', 'spoon', 'bowl',
    'banana', 'apple', 'sandwich', 'orange', 'broccoli', 'carrot', 'hot dog', 'pizza',
    'donut', 'cake', 'chair', 'couch', 'potted plant', 'bed', 'dining table', 'toilet',
    'tv', 'laptop', 'mouse', 'remote', 'keyboard', 'cell phone', 'microwave', 'oven',
    'toaster', 'sink', 'refrigerator', 'book', 'clock', 'vase', 'scissors', 'teddy bear',
    'hair drier', 'toothbrush',
)


class HailoDetector(object):
    def init(self):
        base_path = os.path.dirname(os.path.abspath(__file__))
        hef = HEF(os.path.join(base_path, config['yolo']['hef_path']))
        input_info, = hef.get_input_vstream_infos()
        output_info, = hef.get_output_vstream_infos()
        self._input_name = input_info.name
        self._output_name = output_info.name
        self._input_height, self._input_width, _ = input_info.shape

        device_params = VDevice.create_params()
        device_params.scheduling_algorithm = HailoSchedulingAlgorithm.NONE
        configure_params = ConfigureParams.create_from_hef(hef, HailoStreamInterface.PCIe)
        for network_params in configure_params.values():
            network_params.batch_size = 1

        with ExitStack() as session:
            device = session.enter_context(VDevice(device_params))
            physical_device, = device.get_physical_devices()
            self._temperature_device = session.enter_context(physical_device)
            network, = device.configure(hef, configure_params)
            inputs = InputVStreamParams.make(network, format_type=FormatType.UINT8)
            outputs = OutputVStreamParams.make(network, format_type=FormatType.FLOAT32)
            self._pipeline = session.enter_context(InferVStreams(network, inputs, outputs))
            session.enter_context(network.activate())
            atexit.register(session.pop_all().close)

    def get_temperature(self):
        try:
            temperature = self._temperature_device.control.get_chip_temperature()
        except HailoRTException as exc:
            log(f"Could not read Hailo temperature: {exc}")
            return None
        return max(temperature.ts0_temperature, temperature.ts1_temperature)

    def detect(self, image):
        height, width = image.shape[:2]
        scale = min(self._input_width / width, self._input_height / height)
        resized_width = max(1, round(width * scale))
        resized_height = max(1, round(height * scale))
        left = (self._input_width - resized_width) // 2
        top = (self._input_height - resized_height) // 2

        resized = cv2.resize(image, (resized_width, resized_height))
        padded = cv2.copyMakeBorder(
            resized, top, self._input_height - resized_height - top,
            left, self._input_width - resized_width - left,
            cv2.BORDER_CONSTANT, value=(114, 114, 114),
        )
        rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB)
        detections = self._pipeline.infer({self._input_name: rgb[None]})[self._output_name][0]

        # Hailo returns normalized (ymin, xmin, ymax, xmax, score) rows by class.
        x_scale = width / resized_width
        y_scale = height / resized_height
        objects = []
        for class_id, boxes in enumerate(detections):
            for ymin, xmin, ymax, xmax, score in boxes:
                x1 = int(max(0, min(width, (xmin * self._input_width - left) * x_scale)))
                y1 = int(max(0, min(height, (ymin * self._input_height - top) * y_scale)))
                x2 = int(max(0, min(width, (xmax * self._input_width - left) * x_scale)))
                y2 = int(max(0, min(height, (ymax * self._input_height - top) * y_scale)))
                if x1 < x2 and y1 < y2:
                    objects.append({
                        'name': COCO_NAMES[class_id],
                        'confidence': round(float(score), 2),
                        'xmin': x1,
                        'ymin': y1,
                        'xmax': x2,
                        'ymax': y2,
                    })
        return objects
