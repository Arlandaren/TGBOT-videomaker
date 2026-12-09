# Модели

| файл | что это | лицензия | откуда |
|---|---|---|---|
| `face_detection_yunet_2023mar.onnx` | детектор лица YuNet (кроп, трек лица) | MIT | OpenCV Zoo |
| `modnet_photographic_portrait_matting.onnx` | маска человека MODNet («заголовок за головой», `src/pipeline/matte.py`) | Apache-2.0 | https://huggingface.co/Xenova/modnet (`onnx/model.onnx`), исходник https://github.com/ZHKKKe/MODNet |
| `rnnoise-lq.rnnn` | RNNoise «leavened-quisling»: чистка голоса от постороннего шума (`audio_post.rnnoise_link`, фильтр ffmpeg `arnndn`) | автор: «none of this work is creative and thus none of it is subject to copyright» | https://github.com/GregorR/rnnoise-models (`leavened-quisling-2018-08-31/lq.rnnn`) |

Контрольная сумма MODNet закреплена в коде (`matte.MODEL_SHA256`) и проверяется
тестом: файл в репозитории и файл, под который подобраны пороги, — один и тот же.
