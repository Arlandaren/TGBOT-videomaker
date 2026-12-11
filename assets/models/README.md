# Модели

| файл | что это | лицензия | откуда |
|---|---|---|---|
| `face_detection_yunet_2023mar.onnx` | детектор лица YuNet (кроп, трек лица) | MIT | OpenCV Zoo |
| `modnet_photographic_portrait_matting.onnx` | маска человека MODNet («заголовок за головой», `src/pipeline/matte.py`) | Apache-2.0 | https://huggingface.co/Xenova/modnet (`onnx/model.onnx`), исходник https://github.com/ZHKKKe/MODNet |
| `rvm_mobilenetv3_fp32.onnx` | Robust Video Matting (MobileNetV3): маска человека в сценах «смена фона» и «лист» (`matte.cut_out_scenes`), кадры подряд | GPL-3.0 — работает на своём сервере, не раздаётся | https://github.com/PeterL1n/RobustVideoMatting (релиз v1.0.0) |
| `rnnoise-lq.rnnn` | RNNoise «leavened-quisling»: чистка голоса от постороннего шума (`audio_post.rnnoise_link`, фильтр ffmpeg `arnndn`) | автор: «none of this work is creative and thus none of it is subject to copyright» | https://github.com/GregorR/rnnoise-models (`leavened-quisling-2018-08-31/lq.rnnn`) |

Контрольная сумма MODNet закреплена в коде (`matte.MODEL_SHA256`) и проверяется
тестом: файл в репозитории и файл, под который подобраны пороги, — один и тот же.
У RVM — так же (`matte.VIDEO_MODEL_SHA256`); `SCENE_MATTE=modnet` возвращает вырез
сцен на MODNet.
