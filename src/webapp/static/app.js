/* Mini App. Без сборки и фреймворка: семь экранов, история переходов, API на том же хосте. */
"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// Тексты интерфейса. Язык приходит с сервера (`user.lang`) и меняется в шапке и в профиле.
const I18N = {
  ru: {
    theme: "Сменить тему", back: "Назад", forward: "Вперёд", close: "Закрыть",
    "nav.home": "Главная", "nav.invite": "Рефералка", "nav.studio": "Студия", "nav.edit": "Монтаж", "nav.videos": "Результаты",
    "nav.tariffs": "Тарифы", "nav.profile": "Профиль", "nav.collapse": "Свернуть панель",
    "title.invite": "Приглашайте друзей", "step": "Шаг {n} из 2",
    "home.new": "Новый ролик", "home.new_sub": "Загрузите видео, а мы смонтируем его в трендовом формате",
    "hero.badge": "Создай видео за", "hero.badge_em": "6–10 минут", "hero.title2": "примерно за 6–10 минут", "hero.cta": "Создать ролик",
    "home.recent": "Последнее", "home.all": "Все", "home.invite": "Пригласите друга",
    "home.invite_sub": "Получайте токены с каждой его покупки", "home.invite_bonus": "+{p}% токенов",
    "studio.new_sub": "Ролик для Reels из вашего видео",
    "notif.title": "Уведомления", "notif.empty": "Пока нет уведомлений",
    "notif.done": "Ролик готов", "notif.failed": "Ролик не получился", "notif.failed_sub": "Токены вернулись на баланс",
    "home.empty": "Роликов пока нет", "home.empty_sub": "Первый ролик появится здесь",
    "preview.pause": "Пауза", "preview.play": "Воспроизвести",
    "preview.place": "Новый фон", "preview.chip": "×2 охват",
    "preview.s1": ["это", "пример", "субтитров", "в", "стиле"],
    "preview.s2": ["паузы", "уже", "вырезаны"],
    "preview.s3": ["и", "кадр", "по центру", "лица"],
    "edit.s1_title": "Загрузите видео для ролика",
    "edit.s1_lead": "Выберите одно или несколько видео. Склеим их в один ролик для Reels в заданном вами порядке.",
    "edit.s1_lead_one": "Видео, где человек говорит в камеру. Соберём из него вертикальный ролик с субтитрами.",
    "edit.drop_many": "Можно выбрать сразу несколько",
    "edit.limits": "до {mb} МБ · от {min} с до {max} мин",
    "edit.style": "Стиль субтитров", "edit.font": "Шрифт", "edit.color": "Цвет выделения",
    "edit.sound": "Звук", "edit.frame": "Кадр", "edit.graphics": "Графика",
    "card.captions": "Субтитры",
    "wish.title": "Опишите ролик словами", "wish.go": "Настроить по описанию", "wish.busy": "Читаю описание…",
    "wish.placeholder": "Например: динамично, без музыки, субтитры жёлтые, картинок не надо, начни с самой сильной фразы",
    "wish.hint": "ИИ сам включит нужные настройки. Их можно посмотреть и поправить во вкладке «Вручную».",
    "mode.ai": "Описать ИИ", "mode.manual": "Вручную", "mode.look": "Шаблон",
    "looks.hint": "Готовый стиль одним нажатием. Детали можно поправить во вкладке «Вручную».",
    "looks.on": "Шаблон «{name}» применён",
    "wish.got": "Понял так:", "wish.cant": "Этого пока не умею:", "wish.same": "Настройки уже такие, как вы описали.",
    "wish.empty": "Сначала напишите, каким должен быть ролик",
    "music.title": "Фоновая музыка", "music.placeholder": "HTTPS-ссылка на аудиофайл", "music.paste": "Вставить",
    "music.checking": "Подготавливаем звук…", "music.ready": "Трек готов · {t}", "music.clear": "Убрать трек",
    "music.hint": "Добавьте свой аудиофайл или прямую ссылку",
    "music.off": "Без музыки", "music.auto": "Пусть ИИ выбирает", "music.own": "Своя",
    "music.upload": "Загрузить аудиофайл", "music.link_hint": "Или вставьте прямую HTTPS-ссылку на аудиофайл, который вы вправе использовать.",
    "music.rights": "У меня есть право использовать это аудио", "music.check_link": "Добавить по ссылке",
    "music.need_track": "Добавьте свою музыку или выберите другой вариант.",
    "music.need_rights": "Подтвердите право использовать это аудио.",
    "music.need_https": "Введите прямую HTTPS-ссылку на аудиофайл.",
    "music.catalog": "Треки из библиотеки", "music.current": "Оставить текущий",
    "music.pending": "Дождитесь подготовки аудио.", "music.custom_ready": "Трек готов",
    "music.dropped": "Музыка не успела подготовиться, поэтому ролик будет без неё",
    "edit.requirements": "Требования к видео", "edit.in_chat": "Загрузить в боте",
    "edit.untitled": "Видео", "edit.remove": "Убрать видео",
    "edit.next": "Далее: оформление", "edit.next_idle": "Сначала добавьте видео", "edit.next_ready": "стиль, шрифт и цвет субтитров",
    "edit.back_to_video": "← Вернуться к видео",
    "opt.cut": "Нарезка", "cut.on": "Вырезать паузы", "cut.off": "Без нарезки",
    "cut.on_hint": "Уберём затяжные паузы и долгие «эээ», чтобы ролик стал плотнее.",
    "cut.off_hint": "Видео пойдёт целиком, как снято: только кадр 9:16 и субтитры.",
    "opt.sfx": "Звуковые эффекты", "opt.broll": "Медиа-карточки", "opt.camera": "Движение камеры",
    "opt.studio": "Студийный звук", "opt.tracking": "Слежение за головой", "opt.transitions": "Переходы",
    "opt.grade": "Цветокоррекция", "opt.smooth": "Плавность 60 к/с", "opt.visuals": "Графика и стикеры",
    "opt.title": "Заголовок в начале", "opt.progress": "Полоса прогресса", "opt.music": "Фоновая музыка",
    "opt.captions": "Субтитры",
    "help.captions": ["Субтитры", "Текст вашей речи поверх видео в выбранном стиле. Если выключить субтитры, нарезка, звук, картинки и графика останутся."],
    "help.music": ["Фоновая музыка", "Выберите трек из библиотеки с помощью ИИ или загрузите своё аудио. Громкость можно настроить."],
    "help.cut": ["Нарезка", "Вырезаем затяжные паузы дольше 1.2 секунды и долгие «эээ». Обычные вдохи и слова-паразиты остаются, чтобы речь звучала естественно."],
    "help.sfx": ["Звуковые эффекты", "«Whoosh» на появлении медиа-карточки, при смене крупности и на въезде кадра сбоку. Громкость голоса выравнивается в любом случае."],
    "help.studio": ["Студийный звук", "Убираем гул и шипение, приглушаем свистящие, добавляем голосу разборчивости и плотности. Выключите, если хотите сохранить исходное звучание. Тогда выровняем только громкость."],
    "help.tracking": ["Слежение за головой", "Кадр плавно едет за вами, когда вы двигаетесь, и лицо остаётся в центре. Выключите, если снимаете со штатива и хотите неподвижный кадр: он встанет по вашему обычному положению."],
    "help.transitions": ["Переходы", "На склейках и ударных словах кадр на треть секунды наезжает, въезжает сбоку или вспыхивает. Так склейка выглядит как осознанный приём, а не рывок. Выключите переходы, чтобы оставить жёсткие склейки."],
    "help.grade": ["Цветокоррекция", "Чуть больше контраста и насыщенности, чтобы видео с телефона не выглядело тёмным и плоским. В некоторых стилях добавляем лёгкое затемнение по краям. Выключите, если уже обработали цвет сами."],
    "help.smooth": ["Плавность 60 кадров/с", "Кадр, субтитры и графика двигаются вдвое плавнее. Если выключить, ролик сохранит частоту исходника (обычно 30 кадров/с), а монтаж пойдёт быстрее."],
    "opt.backdrop": "Смена фона",
    "help.backdrop": ["Смена фона", "Там, где вы говорите о другом месте или о том, чего ещё нет («здесь будет крутой дизайн», «я был на Бали»), фон за вами на пару секунд заменяется нарисованной картинкой этого места. ИИ решает, где сменить фон. Работает вместе с «Графикой и стикерами»; ролик собирается примерно на минуту дольше."],
    "help.visuals": ["Графика и стикеры", "Плашки с цифрами и ценами, стикеры и подчёркивания по смыслу сказанного. Чтобы убрать плашки и стикеры из ролика, выключите эту настройку."],
    "help.title": ["Заголовок в начале", "В первые секунды поверх видео появляется крупный заголовок, который ИИ придумывает по вашей речи. Есть не во всех стилях субтитров."],
    "help.progress": ["Полоса прогресса", "Тонкая линия вверху кадра заполняется по ходу ролика: зрителю видно, сколько осталось до конца."],
    "help.broll": ["Медиа-карточки", "Картинки и короткие клипы по смыслу сказанного. Не чаще одного раза за 8 секунд и никогда поверх субтитров."],
    "help.camera": ["Движение камеры", "На резах кадр чередует общий и крупный план, чтобы склейки читались как монтаж. Выключите, если хотите оставить один план на весь ролик."],
    "req.title": "Требования к видео",
    "req.duration": "Длительность от {min} с до {max} мин.", "req.size": "Размер до {mb} МБ.",
    "req.speaker": "В кадре должен быть говорящий человек. Речь должна быть слышна.",
    "req.orientation": "Подойдёт и вертикальное, и горизонтальное: кадр 9:16 соберём сами.",
    "req.clips": "Можно до {n} видео: склеим по порядку в один ролик. Длина считается по всем вместе.",
    "clips.title": "Ваши видео · {n}", "clips.total": "всего {t}", "clips.add": "Добавить ещё видео",
    "clips.max": "В один ролик можно добавить не больше {n} видео.",
    "file.too_long": "Сервер не примет видео длиннее {max} мин.",
    "file.too_short": "Видео короче {min} с не подходит для монтажа.",
    "file.long_video_size": "Ролики длиннее {min} мин.: общий размер исходников не более {mb} МиБ.",
    "req.long_video": "Длиннее {min} мин.: сжатые исходники до {mb} МиБ суммарно, до 1080p и 30 кадров/с. Готовый ролик — до 720p/30 кадров/с.",
    "size.mb": "МБ", "size.gb": "ГБ", "dur.s": "с",
    "cta.edit": "Смонтировать", "cta.choose": "Выбрать видео",
    "layout.single": "Одно видео", "layout.split": "Два видео",
    "split.top_title": "Сверху: что показываете", "split.top_sub": "без звука",
    "split.bottom_title": "Снизу: вы в кадре", "split.bottom_sub": "звук и субтитры отсюда",
    "split.need_both": "добавьте оба видео", "split.top_role": "Сверху", "split.bottom_role": "Снизу",
    "edit.s1_lead_split": "Сверху добавьте то, что показываете. Снизу добавьте видео, где вы в кадре. Соберём из двух видео ролик с субтитрами.",
    "cta.topup": "Пополнить баланс", "cta.missing": "на ролик не хватает {n}", "clips.stashed": "Остальные видео ({n}) вернутся в режиме «Одно видео»",
    "file.too_big": "Файл больше {mb} МБ. Выберите видео поменьше", "cover.missing": "на обложку не хватает {n}",
    "cta.free": "бесплатно для владельца", "cta.ready": "готовый ролик придёт в чат", "cta.pick": "сначала выберите видео", "cta.charge": "спишется {c} из {n}",
    "cta.uploading": "Загрузка {p}%", "cta.checking": "Проверяю видео…", "cta.keep_open": "не закрывайте приложение до 100%",
    "up.progress": "загружено {p}%", "up.done": "загружено ✓", "up.retry": "загрузка прервалась, повторим",
    "chat.go": "Через чат с ботом (можно свернуть)", "chat.title": "Отправьте видео в чат",
    "chat.text": "Настройки сохранены. Пришлите видео боту. Telegram загрузит его, даже если свернуть приложение, и монтаж начнётся сам.",
    "chat.no_music": "Музыка по ссылке добавляется только при загрузке в приложении",
    "upload.lost": "Связь оборвалась во время загрузки. Попробуйте ещё раз.",
    "toast.queued": "Ролик в очереди. Можно добавить следующий.",
    "err.title": "Не получилось",
    "balance.unlimited": "без ограничений",
    "balance.note": "Один ролик стоит {c}. Если монтаж не получится, токены вернутся на баланс.",
    "balance.note_admin": "Вы владелец бота: монтаж бесплатный, баланс не списывается.",
    "status.queued": "в очереди", "status.running": "монтируется", "status.done": "готов", "status.failed": "не получилось", "status.cancelled": "отменён",
    "jobs.all": "Все",
    "jobs.empty": "Роликов пока нет", "jobs.empty_hint": "Загрузите видео. Готовый ролик придёт в чат и появится здесь.",
    "jobs.empty_filter": "Здесь пока пусто",
    "jobs.to_edit": "К монтажу", "jobs.reel": "Монтаж", "jobs.refunded": "Токены вернулись на баланс.",
    "jobs.keep": "хранится до {d}", "jobs.purged_short": "удалён с сервера",
    "jobs.purged": "Удалён с сервера по сроку хранения. В чате ролик остался.",
    "jobs.send": "Прислать в чат", "jobs.sent": "Отправил в чат.", "jobs.not_sent": "Не отправилось",
    "nav.editor": "Редактирование", "ed.build": "Собрать", "ed.scene_of": "{n} / {m}", "ed.general": "Общие",
    "ed.text_scene": "Текст сцены", "ed.picture": "Картинка", "ed.on_picture": "На картинке: «{w}»", "ed.own_picture": "Своё фото",
    "ed.cut_words": "Вырезать слова", "ed.cut_n": "вырезано: {n}", "ed.media": "Фото",
    "ed.media_pic": "картинка", "ed.media_own": "своё фото",
    "ed.position": "Расположение текста", "ed.size": "Размер текста",
    "ed.pos.auto": "Как в ролике", "ed.pos.top": "Сверху", "ed.pos.center": "По центру", "ed.pos.bottom": "Снизу",
    "ed.size.s": "Маленький", "ed.size.m": "Средний", "ed.size.l": "Крупный",
    "ed.trim": "Вырезать", "ed.trim_split": "Разрезать", "ed.trim_delete": "Удалить",
    "ed.trim_restore": "Вернуть", "ed.trim_done": "Готово", "ed.trim_piece": "Кусок {s} с · {t}",
    "ed.trim_piece_cut": "Вырезано {s} с · {t}", "ed.trim_pick": "Нажмите на кусок ленты, чтобы выбрать его",
    "ed.trim_hint": "Листайте ленту пальцем. Кнопка «Разрезать» делит видео под белой чертой. Отделите лишний фрагмент с двух сторон, нажмите на него и удалите.",
    "ed.trim_all": "Так в ролике ничего не останется", "ed.trim_edge": "Здесь уже край куска",
    "ed.zoom_in": "Крупнее", "ed.zoom_out": "Мельче",
    "ed.layout": "Оформление", "ed.layout.backdrop": "Смена фона", "ed.layout.paper": "Белый лист",
    "ed.layout.card_top": "Доска", "ed.layout.phone": "Рамка телефона", "ed.layout_off": "убрано",
    "ed.layout_hint": "На этом отрезке используется раскладка «{l}». Уберите её, чтобы оставить исходное видео.",
    "ed.layout_back_hint": "Оформление «{l}» убрано: здесь будет видео как снято.",
    "ed.layout_remove": "Убрать оформление", "ed.layout_keep": "Вернуть оформление", "ed.layout_gone": "оформление убрано",
    "ed.music.title": "Фоновая музыка", "ed.music.current": "Текущий трек", "ed.music.volume": "Громкость при сборке",
    "ed.music.preview": "Прослушать трек", "ed.music.preview_error": "Не удалось воспроизвести трек",
    "ed.music.upload": "Загрузить свой аудиофайл", "ed.music.uploading": "Загружаем аудио…", "ed.music.own": "Свой аудиофайл",
    "ed.music.quiet": "Тише", "ed.music.keep": "Как сейчас", "ed.music.default": "Обычная", "ed.music.loud": "Громче",
    "ed.music.off": "Без музыки", "ed.music.on": "Вернуть музыку",
    "ed.grade": "Цветокоррекция", "ed.grade.on": "Включена", "ed.grade.off": "Выключена",
    "ed.fix_spread": "«{a}» → «{b}»: исправится и в надписях ролика, и в других сценах",
    "ed.save": "Сохранить", "ed.done": "Готово", "ed.no_text": "Без текста", "ed.no_scenes": "В этом ролике нет речи, поэтому нет сцен для правки",
    "ed.speech": "Речь · текста в кадре нет", "ed.show_text": "Текст в кадре", "ed.show.on": "показан", "ed.show.off": "скрыт",
    "ed.cut_hint": "Нажмите на слова, чтобы убрать их из кадра и звука.",
    "ed.upload": "Добавить фото", "ed.uploading": "Загружаю фото…", "ed.remove_pic": "Убрать картинку",
    "ed.media_hint": "Выберите до {n} фото. Они появятся по очереди поверх видео в этой сцене.",
    "ed.replace_pic": "Свои фото заменят текущую картинку.", "ed.photos": "{n} фото",
    "ed.photo": "Фото {n}", "ed.earlier": "Показать фото {n} раньше", "ed.later": "Показать фото {n} позже",
    "ed.remove_photo": "Убрать фото {n}", "ed.photo_limit": "В одной сцене может быть до {n} фото.",
    "ed.upload_progress": "Загружаю фото {n} из {m}…", "ed.upload_error": "Не удалось добавить: {files}. {error}",
    "ed.title": "Заголовок в начале", "ed.sound": "Звук", "ed.undo": "Отменить", "ed.redo": "Вернуть",
    "ed.confirm": "Собрать новую версию ролика? Спишется {c}.",
    "ed.started": "Собираю версию {n}. Готовый ролик придёт в чат.", "ed.nothing": "Сначала что-нибудь поменяйте",
    "ed.leave": "Правки не сохранятся.", "ed.leave_title": "Выйти из редактора?", "ed.leave_ok": "Выйти",
    "ed.no_tokens_title": "Не хватает токенов", "ed.hint_cost": "Сборка стоит {c}.",
    "ed.no_tokens": "Сборка версии стоит {c}, на балансе {n}. Пополните баланс и вернитесь назад. Правки сохранятся.",
    "ed.confirm_title": "Новая версия", "ed.cancel": "Отмена", "ed.sending": "Отправляю правки…",
    "ed.preview": "После сборки", "ed.changed": "изменено", "ed.preview_cut": "вырезано: {w}",
    "ed.hint": "Правок: {n}. Нажмите «Собрать», чтобы получить новую версию ролика с этими правками.",
    "ed.global": "общие настройки для всего ролика",
    "jobs.edit": "Редактировать", "jobs.version": "{t} · версия {n}",
    "jobs.download": "Скачать оригинал (полное качество)", "jobs.download_cover": "Скачать изображение",
    "trial.ready": "Твой первый ролик готов!",
    "trial.starter": "Стартовый пакет · один раз",
    "trial.starter_terms": "Открой оригинал без водяного знака и получи {n} токенов на следующий ролик.",
    "trial.pay_now": "Открыть за {price}",
    "trial.preupload": "Бесплатное превью с водяным знаком. Оригинал без знака открывается после первой оплаты.",
    "trial.preupload_starter": "Бесплатное превью с водяным знаком. Первый платёж {price} откроет оригинал и даст {n} токенов на следующий ролик.",
    "edit.speech_hint": "Говорите на камеру. Поддерживаем субтитры на кириллице и латинице (например русский и английский); без разборчивой речи результат не получится. Обычно монтаж занимает 6–10 минут, готовый ролик пришлём в чат.",
    "trial.badge": "Пробная версия",
    "trial.title": "Забери видео без водяного знака",
    "trial.subtitle": "Ролик уже смонтирован. Пополни баланс на любую доступную сумму, и оригинал сразу станет доступен.",
    "trial.benefit_quality": "Полное качество исходного результата",
    "trial.benefit_clean": "Никакого водяного знака",
    "trial.benefit_keep": "Токены остаются на следующие ролики",
    "trial.price": "Пакеты от {price}",
    "trial.unlock": "Открыть чистый ролик",
    "trial.free_download": "Скачать пробную версию",
    "trial.free_hint": "Можно скачать сейчас с водяным знаком",
    "trial.unlocked": "Оригинал разблокирован!",
    "trial.pay_hint": "Первое пополнение открывает все твои оригиналы без повторного монтажа.",
    "studio.more": "Ещё в студии", "cover.title": "Баннеры и обложки", "cover.sub": "Для Reels, YouTube и соцсетей", "cover.reel": "Ролик",
    "cover.random": "Случайные", "cover.all": "Все стили", "cover.less": "Свернуть", "cover.caption": "Надпись",
    "cover.format": "Формат", "cover.who": "Источник изображения", "cover.graphic": "Графика", "cover.graphic_hint": "Создадим абстрактный фон с надписью — не нужно загружать фото.", "cover.need_text": "Введите надпись для баннера", "cover.from_video": "Из ролика", "cover.from_photo": "Своё фото",
    "cover.video_hint": "Возьмём кадр, где вас хорошо видно анфас.",
    "cover.photo_hint": "Загрузите фото, где вас хорошо видно. Надпись появится под лицом.",
    "cover.photo_pick": "Выбрать фото", "cover.photo_done": "Фото загружено · заменить",
    "cover.go": "Создать обложку", "cover.charge": "спишется {c} из {n}", "cover.free": "готовая обложка придёт в чат",
    "cover.need_reel": "Сначала смонтируйте ролик", "cover.need_reel_sub": "Обложка делается из готового ролика.",
    "cover.need_photo": "сначала выберите фото",
    "cover.started": "Рисую обложку. Она придёт в чат и появится в «Результатах».", "cover.ready": "Обложка готова",
    "jobs.reels": "Ролики", "jobs.covers": "Обложки",
    "tariffs.balance": "Баланс", "tariffs.history": "История", "tariffs.package": "Пакет", "tariffs.method": "Способ оплаты",
    "pkg.per": "до {n} {w}", "pkg.rub": "≈ {n} ₽", "pkg.popular": "популярный", "pkg.save": "выгода −{n}%",
    "pay.button": "Оплатить {n} ⭐", "pay.button_rub": "Оплатить {n} ₽", "pay.sub": "{n} {w} на баланс",
    "method.applepay": "Apple Pay", "method.googlepay": "Google Pay",
    "method.card": "Visa / Mastercard (Европа) 🌍", "method.sbp": "СБП 💳", "method.crypto": "Криптовалюта 🪙",
    "method.stars": "Telegram Stars ⭐", "method.from": "от {n} ₽",
    "pay.opening": "Открываю оплату…", "pay.waiting": "Ждём оплату. После оплаты вернитесь в приложение: токены придут в течение минуты",
    "pay.not_paid": "Оплата пока не подтверждена. Если банк уже списал деньги, дождитесь обновления баланса или обратитесь в поддержку.",
    "pay.resume": "Вернуться к оплате",
    "pay.resume_live": "Есть незавершённая оплата. Вернись по той же ссылке, повторный заказ не нужен.",
    "pay.resume_wait": "Есть незавершённая оплата. Вернись в ранее открытое окно банка или дождись проверки статуса.",
    "pay.resume_expired": "Ссылка оплаты истекла. Если оплата уже начата, дождись подтверждения банка.",
    "pay.resume_check": "Проверяем ранее начатую оплату…",
    "pay.resume_unavailable": "Не удалось открыть ссылку. Вернись в окно банка или дождись проверки статуса.",
    "pay.title": "Оплата", "pay.update": "Обновите Telegram: эта версия не поддерживает оплату звёздами.",
    "pay.failed": "Оплата не прошла", "pay.failed_text": "Звёзды не списаны. Попробуйте ещё раз.",
    "pay.crediting": "Оплачено. Зачисляю…", "pay.credited": "Зачислено: {n} {w}.", "pay.later": "Оплата прошла, баланс обновится через минуту.",
    "history.title": "История", "history.empty": "Оплат пока не было",
    "history.payment": "Покупка пакета", "history.bonus": "Бонус за друга", "history.bonus2": "Бонус за друга друга",
    "invite.lead": "За каждую оплату друга вы получаете {p}% от купленных им токенов прямо на баланс.{s}",
    "invite.your_link": "Ваша ссылка", "invite.copy": "Скопировать", "invite.share": "Поделиться",
    "invite.copied": "Ссылка скопирована",
    "invite.all_time": "За всё время", "invite.came": "Пришли", "invite.paid": "Оплатили", "invite.earned": "Токенов",
    "invite.today": "+{n} сегодня",
    "invite.credit": "Накоплено {n} токена. Как только накопится целый токен, он поступит на баланс.",
    "invite.friends": "Приглашённые", "invite.sum_came": "пришли", "invite.sum_paid": "оплатили",
    "invite.sum_came_one": "пришёл", "invite.sum_paid_one": "оплатил",
    "invite.shown": "Показаны последние {n} из {total}",
    "invite.none_period": "За этот период по вашей ссылке никто не зарегистрировался.",
    "invite.none_all": "По вашей ссылке пока никто не зарегистрировался.",
    "invite.friend_paid": "оплатил", "invite.friend_waiting": "ещё не покупал", "invite.noname": "Без имени",
    "period.7": "7 дней", "period.30": "30 дней", "period.0": "Всё время", "period.title": "Период",
    "partner.title": "Деньги вместо токенов", "partner.terms": "Условия", "partner.become": "Стать партнёром",
    "partner.sub": "Получайте {p}% от оплат приглашённых деньгами, а не токенами.",
    "partner.payout": "Выплата", "partner.payout_foot": "{p}% · на карту",
    "partner.terms_text": "Партнёрам платим за приглашённых деньгами, а не токенами: {p}% с каждой их оплаты.{s} Нажмите «Стать партнёром», чтобы сразу получить статус.",
    "partner.you": "Вы партнёр", "partner.you_sub": "Вы получаете {p}% от оплат приглашённых деньгами.",
    "partner.earned": "Заработано", "partner.earned_foot": "{p}% · от друзей",
    "partner.earned_foot2": "{p}% + {s}% · друзья и их друзья",
    "partner.you_terms": "Вы партнёр: с каждой оплаты приглашённых вам начисляется {p}% от суммы деньгами, а не токенами.{s} Заработок виден на этой странице. Для выплаты напишите в поддержку.",
    "partner.done": "Готово, вы партнёр! Теперь вы получаете деньги",
    "invite.lead_partner": "За каждую оплату друга вам начисляется {p}% от суммы деньгами.{s}",
    "invite.second": " Оплаты тех, кого пригласят ваши друзья, принесут вам ещё {p}%.",
    "invite.second_title": "Друзья друзей · {p}%:",
    "home.invite_sub_partner": "Получайте деньги с каждой его покупки",
    "home.invite_bonus_partner": "+{p}% деньгами",
    "profile.invite_sub_partner": "Деньгами: {p}% с каждой оплаты",
    "invite.text": "Монтирую вертикальные ролики за пару минут: субтитры, паузы, кадр 9:16.",
    "profile.noname": "Без имени",
    "profile.language": "Язык", "profile.theme": "Тема",
    "profile.season": "Новогодний режим",
    "hero.badge_ny": "С наступающим!", "hero.badge_ny_em": "Видео за 2 минуты",
    "profile.invite": "Пригласить друга", "profile.invite_sub": "{p}% с каждой оплаты на ваш баланс",
    "profile.channel": "Официальный канал", "profile.support": "Поддержка",
    "profile.offer": "Публичная оферта", "profile.privacy": "Политика конфиденциальности",
    "profile.hint_admin": "Вы в списке владельцев: монтаж без списаний. Чтобы проверить оплату как обычный пользователь, уберите свой id из ADMIN_IDS.",
    "blocker.title": "Откройте из Telegram", "blocker.text": "Приложение работает внутри бота: нажмите кнопку «Открыть» в чате.",
    "blocker.failed": "Не получилось открыть",
  },
  en: {
    theme: "Toggle theme", back: "Back", forward: "Forward", close: "Close",
    "nav.home": "Home", "nav.invite": "Referrals", "nav.studio": "Studio", "nav.edit": "Editor", "nav.videos": "Results",
    "nav.tariffs": "Pricing", "nav.profile": "Profile", "nav.collapse": "Collapse sidebar",
    "title.invite": "Invite friends", "step": "Step {n} of 2",
    "home.new": "New reel", "home.new_sub": "Upload a video and we'll edit it in a trending format",
    "hero.badge": "Create a video in", "hero.badge_em": "6–10 minutes", "hero.title2": "in around 6–10 minutes", "hero.cta": "Create reel",
    "home.recent": "Recent", "home.all": "All", "home.invite": "Invite a friend",
    "home.invite_sub": "Earn tokens from every purchase they make", "home.invite_bonus": "+{p}% tokens",
    "studio.new_sub": "From a video to a finished Reel",
    "notif.title": "Notifications", "notif.empty": "No notifications yet",
    "notif.done": "Your reel is ready", "notif.failed": "The reel failed", "notif.failed_sub": "The tokens went back to your balance",
    "home.empty": "No videos yet", "home.empty_sub": "Your first reel will show up here",
    "preview.pause": "Pause", "preview.play": "Play",
    "preview.place": "New background", "preview.chip": "×2 reach",
    "preview.s1": ["this", "is", "captions", "in", "style"],
    "preview.s2": ["pauses", "are", "gone"],
    "preview.s3": ["and", "the frame", "follows", "the face"],
    "edit.s1_title": "Upload a video for your reel",
    "edit.s1_lead": "Choose one or several videos. We'll join them into one reel in the order you set.",
    "edit.s1_lead_one": "A video of someone talking to the camera. We'll turn it into a vertical reel with captions.",
    "edit.drop_many": "Several at once works too",
    "edit.limits": "up to {mb} MB · {min} s to {max} min",
    "edit.style": "Caption style", "edit.font": "Typeface", "edit.color": "Highlight colour",
    "edit.sound": "Sound", "edit.frame": "Frame", "edit.graphics": "Graphics",
    "card.captions": "Captions",
    "wish.title": "Describe the reel in words", "wish.go": "Set up from the description", "wish.busy": "Reading the description…",
    "wish.placeholder": "For example: dynamic, no music, yellow captions, no pictures, start with the strongest line",
    "wish.hint": "AI picks the settings. You can see and adjust them in the “Manual” tab.",
    "mode.ai": "Describe to AI", "mode.manual": "Manual", "mode.look": "Template",
    "looks.hint": "A ready-made style in one tap. Fine-tune it on the “Manual” tab.",
    "looks.on": "Template “{name}” applied",
    "wish.got": "Got it:", "wish.cant": "Can't do this yet:", "wish.same": "The settings already match your description.",
    "wish.empty": "First write how the reel should look",
    "music.title": "Background music", "music.placeholder": "HTTPS audio file link", "music.paste": "Paste",
    "music.checking": "Preparing audio…", "music.ready": "Track ready · {t}", "music.clear": "Remove track",
    "music.hint": "Add your own audio file or a direct link",
    "music.off": "No music", "music.auto": "Let AI choose", "music.own": "My own",
    "music.upload": "Upload audio file", "music.link_hint": "Or enter a direct HTTPS link to audio that you have the right to use.",
    "music.rights": "I have the right to use this audio", "music.check_link": "Add from link",
    "music.need_track": "Add your own music or choose another option.",
    "music.need_rights": "Confirm that you have the right to use this audio.",
    "music.need_https": "Enter a direct HTTPS link to an audio file.",
    "music.catalog": "Tracks from the library", "music.current": "Keep current",
    "music.pending": "Wait until the audio is ready.", "music.custom_ready": "Track ready",
    "music.dropped": "The music wasn't ready, so the video will have no music",
    "edit.requirements": "Video requirements", "edit.in_chat": "Upload in the bot",
    "edit.untitled": "Video", "edit.remove": "Remove video",
    "edit.next": "Next: design", "edit.next_idle": "Add a video first", "edit.next_ready": "caption style, typeface and colour",
    "edit.back_to_video": "← Back to the video",
    "opt.cut": "Cutting", "cut.on": "Cut pauses", "cut.off": "No cutting",
    "cut.on_hint": "We'll remove long pauses and drawn-out “umm”s to tighten up the reel.",
    "cut.off_hint": "The video stays whole, as shot: just the 9:16 frame and captions.",
    "opt.sfx": "Sound effects", "opt.broll": "Media cards", "opt.camera": "Camera movement",
    "opt.studio": "Studio sound", "opt.tracking": "Head tracking", "opt.transitions": "Transitions",
    "opt.grade": "Colour correction", "opt.smooth": "Smooth 60 fps", "opt.visuals": "Graphics and stickers",
    "opt.title": "Opening title", "opt.progress": "Progress bar", "opt.music": "Background music",
    "opt.captions": "Captions",
    "help.captions": ["Captions", "Your speech as text over the video, in the chosen style. Turn it off and the reel is made without captions: cuts, sound, images and graphics stay."],
    "help.music": ["Background music", "Let AI pick a track from the library or upload your own audio. Adjust its volume."],
    "help.cut": ["Cutting", "We remove pauses longer than 1.2 seconds and long “umm”s. Normal breaths and filler words stay, so the speech sounds natural."],
    "help.sfx": ["Sound effects", "A “whoosh” when a media card appears, when the shot size changes and when the frame slides in. Voice loudness is levelled either way."],
    "help.studio": ["Studio sound", "We remove hum and hiss, soften harsh “s” sounds and make the voice clearer and fuller. If you turn it off, we'll only level the loudness and leave the rest of the sound as recorded."],
    "help.tracking": ["Head tracking", "The frame follows you smoothly as you move, keeping your face centred. Turn it off if you shoot on a tripod and want a still frame: it settles on your usual position."],
    "help.transitions": ["Transitions", "At cuts and on stressed words the frame punches in, slides in or flashes for a third of a second. This makes the cut feel deliberate rather than abrupt. Turn it off to keep hard cuts."],
    "help.grade": ["Colour correction", "A touch more contrast and saturation so phone footage doesn't look dark and flat; some styles add a slight vignette. Turn it off if you've already graded the video."],
    "help.smooth": ["Smooth 60 fps", "The frame, captions and graphics move twice as smoothly. Turn it off to keep the source frame rate (usually 30 fps) and speed up editing."],
    "opt.backdrop": "Background change",
    "help.backdrop": ["Background change", "Where you talk about another place or something that doesn't exist yet (“this will be a great design”, “I was in Bali”), the background behind you turns into a generated picture of that place for a couple of seconds. The AI decides where. Works together with “Graphics and stickers”; the reel takes about a minute longer to build."],
    "help.visuals": ["Graphics and stickers", "Number and price chips, stickers and underlines that match what's being said. Turn it off for a reel without chips and stickers."],
    "help.title": ["Opening title", "A large title appears over the video in the first few seconds. AI writes it based on what you say. Not every caption style has one."],
    "help.progress": ["Progress bar", "A thin line at the top fills as the reel plays, so viewers see how much is left."],
    "help.broll": ["Media cards", "Images and short clips that match what's being said. At most one every 8 seconds, and never over the captions."],
    "help.camera": ["Camera movement", "At cuts the frame alternates between wide and close-up so the edits read as editing. Turn it off to keep one shot throughout."],
    "req.title": "Video requirements",
    "req.duration": "Length from {min} s to {max} min.", "req.size": "Up to {mb} MB.",
    "req.speaker": "A person talking on camera, with audible speech.",
    "req.orientation": "Portrait or landscape both work. We'll build the 9:16 frame for you.",
    "req.clips": "Up to {n} videos: we join them in order into one reel. The length is counted across all of them.",
    "clips.title": "Your videos · {n}", "clips.total": "{t} total", "clips.add": "Add another video",
    "clips.max": "One reel takes up to {n} videos.",
    "file.too_long": "The server won't accept videos longer than {max} min.",
    "file.too_short": "Videos shorter than {min} s are too short to edit.",
    "file.long_video_size": "Videos longer than {min} min: combined sources must be at most {mb} MiB.",
    "req.long_video": "Over {min} min: compressed sources up to {mb} MiB combined, up to 1080p and 30 fps. Finished video up to 720p/30 fps.",
    "size.mb": "MB", "size.gb": "GB", "dur.s": "s",
    "cta.edit": "Create reel", "cta.choose": "Choose a video",
    "layout.single": "One video", "layout.split": "Two videos",
    "split.top_title": "Top: what you show", "split.top_sub": "muted",
    "split.bottom_title": "Bottom: you on camera", "split.bottom_sub": "sound and captions come from here",
    "split.need_both": "add both videos", "split.top_role": "Top", "split.bottom_role": "Bottom",
    "edit.s1_lead_split": "Put what you're showing on top and your on-camera video below. We'll turn the two videos into a reel with captions.",
    "cta.topup": "Top up balance", "cta.missing": "{n} short of a reel", "clips.stashed": "The other videos ({n}) will return when you switch back to “One video”",
    "file.too_big": "The file is over {mb} MB. Pick a smaller video", "cover.missing": "{n} short of a cover",
    "cta.free": "free for the owner", "cta.ready": "the finished reel arrives in the chat", "cta.pick": "pick a video first", "cta.charge": "uses {c} of your {n}",
    "cta.uploading": "Uploading {p}%", "cta.checking": "Checking the video…", "cta.keep_open": "don't close the app until 100%",
    "up.progress": "uploaded {p}%", "up.done": "uploaded ✓", "up.retry": "upload interrupted; we'll retry",
    "chat.go": "Via the bot chat (you can minimise)", "chat.title": "Send the video to the chat",
    "chat.text": "Settings saved. Send the video to the bot. Telegram will upload it even if you minimise the app, and editing will start automatically.",
    "chat.no_music": "Music from a link is added only when uploading in the app",
    "upload.lost": "The connection dropped during upload. Please try again.",
    "toast.queued": "Video queued. You can add another one.",
    "err.title": "Something went wrong",
    "balance.unlimited": "unlimited",
    "balance.note": "One reel is {c}. If editing fails, the tokens go back to your balance.",
    "balance.note_admin": "You own this bot: editing is free and your balance isn't used.",
    "status.queued": "queued", "status.running": "editing", "status.done": "ready", "status.failed": "failed", "status.cancelled": "cancelled",
    "jobs.all": "All",
    "jobs.empty": "No videos yet", "jobs.empty_hint": "Upload a video. The finished reel will arrive in the chat and show up here.",
    "jobs.empty_filter": "Nothing here yet",
    "jobs.to_edit": "Go to editor", "jobs.reel": "Reel", "jobs.refunded": "The tokens went back to your balance.",
    "jobs.keep": "kept until {d}", "jobs.purged_short": "removed from the server",
    "jobs.purged": "Removed from the server after the storage period. It's still in your chat.",
    "jobs.send": "Send to chat", "jobs.sent": "Sent to the chat.", "jobs.not_sent": "Couldn't send",
    "nav.editor": "Editing", "ed.build": "Build", "ed.scene_of": "{n} / {m}", "ed.general": "General",
    "ed.text_scene": "Scene text", "ed.picture": "Picture", "ed.on_picture": "On the picture: “{w}”", "ed.own_picture": "Your photo",
    "ed.cut_words": "Cut words", "ed.cut_n": "cut: {n}", "ed.media": "Photo",
    "ed.media_pic": "picture", "ed.media_own": "your photo",
    "ed.position": "Text position", "ed.size": "Text size",
    "ed.pos.auto": "As in the reel", "ed.pos.top": "Top", "ed.pos.center": "Centre", "ed.pos.bottom": "Bottom",
    "ed.size.s": "Small", "ed.size.m": "Medium", "ed.size.l": "Large",
    "ed.trim": "Cut", "ed.trim_split": "Split", "ed.trim_delete": "Delete",
    "ed.trim_restore": "Restore", "ed.trim_done": "Done", "ed.trim_piece": "Piece {s} s · {t}",
    "ed.trim_piece_cut": "Cut {s} s · {t}", "ed.trim_pick": "Tap a piece of the strip to select it",
    "ed.trim_hint": "Scroll the strip with your finger. “Split” cuts at the white line. Cut on both sides of the part you don't want, then tap it and delete it.",
    "ed.trim_all": "Nothing would be left in the reel", "ed.trim_edge": "There is already an edge here",
    "ed.zoom_in": "Zoom in", "ed.zoom_out": "Zoom out",
    "ed.layout": "Layout", "ed.layout.backdrop": "New background", "ed.layout.paper": "White sheet",
    "ed.layout.card_top": "Board", "ed.layout.phone": "Phone frame", "ed.layout_off": "removed",
    "ed.layout_hint": "For these seconds the usual frame is replaced by “{l}”. Remove it and the video stays as filmed.",
    "ed.layout_back_hint": "“{l}” is removed: the video stays as filmed here.",
    "ed.layout_remove": "Remove the layout", "ed.layout_keep": "Bring the layout back", "ed.layout_gone": "layout removed",
    "ed.music.title": "Background music", "ed.music.current": "Current track", "ed.music.volume": "Volume in the finished video",
    "ed.music.preview": "Listen to the track", "ed.music.preview_error": "Couldn't play this track",
    "ed.music.upload": "Upload your own audio", "ed.music.uploading": "Uploading audio…", "ed.music.own": "Your audio file",
    "ed.music.quiet": "Quieter", "ed.music.keep": "As it is", "ed.music.default": "Default", "ed.music.loud": "Louder",
    "ed.music.off": "No music", "ed.music.on": "Bring the music back",
    "ed.grade": "Colour correction", "ed.grade.on": "On", "ed.grade.off": "Off",
    "ed.fix_spread": "“{a}” → “{b}”: fixed in the reel's labels and other scenes too",
    "ed.save": "Save", "ed.done": "Done", "ed.no_text": "No text", "ed.no_scenes": "This reel has no speech, so there are no scenes to edit",
    "ed.speech": "Speech · no text on screen", "ed.show_text": "Text on screen", "ed.show.on": "shown", "ed.show.off": "hidden",
    "ed.cut_hint": "Tap the words you want to remove from the video and audio.",
    "ed.upload": "Add photos", "ed.uploading": "Uploading the photo…", "ed.remove_pic": "Remove the picture",
    "ed.media_hint": "Choose up to {n} photos. They’ll appear one at a time over the video in this scene.",
    "ed.replace_pic": "Your photos will replace the current picture.", "ed.photos": "{n} photos",
    "ed.photo": "Photo {n}", "ed.earlier": "Show photo {n} earlier", "ed.later": "Show photo {n} later",
    "ed.remove_photo": "Remove photo {n}", "ed.photo_limit": "You can add up to {n} photos per scene.",
    "ed.upload_progress": "Uploading photo {n} of {m}…", "ed.upload_error": "Couldn’t add: {files}. {error}",
    "ed.title": "Opening title", "ed.sound": "Sound", "ed.undo": "Undo", "ed.redo": "Redo",
    "ed.confirm": "Build a new version of the reel? It costs {c}.",
    "ed.started": "Building version {n}. The finished reel will arrive in the chat.", "ed.nothing": "Change something first",
    "ed.leave": "Your edits won't be saved.", "ed.leave_title": "Leave the editor?", "ed.leave_ok": "Leave",
    "ed.no_tokens_title": "Not enough tokens", "ed.hint_cost": "A build costs {c}.",
    "ed.no_tokens": "Building a version costs {c}; your balance is {n}. Top up and go back. Your edits will be kept.",
    "ed.confirm_title": "New version", "ed.cancel": "Cancel", "ed.sending": "Sending your edits…",
    "ed.preview": "After the build", "ed.changed": "changed", "ed.preview_cut": "cut: {w}",
    "ed.hint": "Edits: {n}. Tap “Build” to get a new version of the reel with your edits.",
    "ed.global": "general settings apply to the whole reel",
    "jobs.edit": "Edit", "jobs.version": "{t} · version {n}",
    "jobs.download": "Download original (full quality)", "jobs.download_cover": "Download image",
    "trial.ready": "Your first reel is ready!",
    "trial.starter": "Starter pack · one time",
    "trial.starter_terms": "Unlock the clean original and get {n} tokens for your next reel.",
    "trial.pay_now": "Unlock for {price}",
    "trial.preupload": "Free watermarked preview. Your clean original unlocks with the first payment.",
    "trial.preupload_starter": "Free watermarked preview. Your first payment of {price} unlocks the original and gives you {n} tokens for your next reel.",
    "edit.speech_hint": "Speak clearly to the camera. Captions support Cyrillic and Latin scripts (such as Russian and English); editing requires intelligible speech. Editing usually takes around 6–10 minutes and the result arrives in chat.",
    "trial.badge": "Trial preview",
    "trial.title": "Get your video without the watermark",
    "trial.subtitle": "Your video is already edited. Make any available first top-up to unlock the original instantly.",
    "trial.benefit_quality": "Full-quality original export",
    "trial.benefit_clean": "No watermark",
    "trial.benefit_keep": "Keep your tokens for future reels",
    "trial.price": "Packages from {price}",
    "trial.unlock": "Unlock clean video",
    "trial.free_download": "Download trial preview",
    "trial.free_hint": "You can download a watermarked preview now",
    "trial.unlocked": "Original unlocked!",
    "trial.pay_hint": "Your first top-up unlocks all your original videos, without re-editing.",
    "studio.more": "More in the studio", "cover.title": "Banners & covers", "cover.sub": "For Reels, YouTube and social media", "cover.reel": "Reel",
    "cover.random": "Shuffle", "cover.all": "All styles", "cover.less": "Show fewer", "cover.caption": "Caption",
    "cover.format": "Format", "cover.who": "Image source", "cover.graphic": "Graphic", "cover.graphic_hint": "Create an abstract backdrop with a caption — no photo required.", "cover.need_text": "Enter a banner caption", "cover.from_video": "From the reel", "cover.from_photo": "My photo",
    "cover.video_hint": "We'll take a frame where your face is clearly visible.",
    "cover.photo_hint": "Upload a photo where you're clearly visible. The caption will appear below your face.",
    "cover.photo_pick": "Choose a photo", "cover.photo_done": "Photo uploaded · replace",
    "cover.go": "Create cover", "cover.charge": "uses {c} of your {n}", "cover.free": "the finished cover arrives in the chat",
    "cover.need_reel": "Edit a reel first", "cover.need_reel_sub": "A cover is made from a finished reel.",
    "cover.need_photo": "choose a photo first",
    "cover.started": "Making the cover. It will arrive in the chat and show up in “Results”.", "cover.ready": "Your cover is ready",
    "jobs.reels": "Reels", "jobs.covers": "Covers",
    "tariffs.balance": "Balance", "tariffs.history": "History", "tariffs.package": "Package", "tariffs.method": "Payment method",
    "pkg.per": "up to {n} {w}", "pkg.rub": "≈ {n} ₽", "pkg.popular": "popular", "pkg.save": "save {n}%",
    "pay.button": "Pay {n} ⭐", "pay.button_rub": "Pay {n} ₽", "pay.sub": "{n} {w} to your balance",
    "method.applepay": "Apple Pay", "method.googlepay": "Google Pay",
    "method.card": "Visa / Mastercard (Europe) 🌍", "method.sbp": "SBP 💳", "method.crypto": "Crypto 🪙",
    "method.stars": "Telegram Stars ⭐", "method.from": "from {n} ₽",
    "pay.opening": "Opening the payment page…", "pay.waiting": "Waiting for payment. Return to the app after paying. Tokens will arrive within a minute",
    "pay.not_paid": "Payment has not been confirmed yet. If your bank charged you, wait for a balance update or contact support.",
    "pay.resume": "Return to payment",
    "pay.resume_live": "A checkout is still open. Return to the same link; no new order is needed.",
    "pay.resume_wait": "A checkout is still open. Return to the bank window opened earlier or wait for the status check.",
    "pay.resume_expired": "The payment link has expired. If you already started paying, wait for the bank to confirm.",
    "pay.resume_check": "Checking your earlier checkout…",
    "pay.resume_unavailable": "We couldn't reopen this link. Return to the bank window or wait for the status check.",
    "pay.title": "Payment", "pay.update": "Please update Telegram. This version doesn't support payments with Stars.",
    "pay.failed": "Payment failed", "pay.failed_text": "No Stars were charged. Please try again.",
    "pay.crediting": "Paid. Adding to your balance…", "pay.credited": "Added: {n} {w}.", "pay.later": "Payment received; your balance will update in a minute.",
    "history.title": "History", "history.empty": "No payments yet",
    "history.payment": "Package purchase", "history.bonus": "Friend bonus", "history.bonus2": "Friend-of-a-friend bonus",
    "invite.lead": "Every time a friend pays, you get {p}% of the tokens they bought, straight to your balance.{s}",
    "invite.your_link": "Your link", "invite.copy": "Copy", "invite.share": "Share",
    "invite.copied": "Link copied",
    "invite.all_time": "All time", "invite.came": "Joined", "invite.paid": "Paid", "invite.earned": "Tokens",
    "invite.today": "+{n} today",
    "invite.credit": "You've saved {n} of a token. Once you've saved a whole token, it'll be added to your balance.",
    "invite.friends": "Invited", "invite.sum_came": "joined", "invite.sum_paid": "paid",
    "invite.sum_came_one": "joined", "invite.sum_paid_one": "paid",
    "invite.shown": "Showing the latest {n} of {total}",
    "invite.none_period": "Nobody signed up with your link in this period.",
    "invite.none_all": "Nobody has signed up with your link yet.",
    "invite.friend_paid": "paid", "invite.friend_waiting": "hasn't bought yet", "invite.noname": "No name",
    "period.7": "7 days", "period.30": "30 days", "period.0": "All time", "period.title": "Period",
    "partner.title": "Money instead of tokens", "partner.terms": "Terms", "partner.become": "Become a partner",
    "partner.sub": "Earn {p}% of your invited friends' payments in money, not tokens.",
    "partner.payout": "Payout", "partner.payout_foot": "{p}% · to your card",
    "partner.terms_text": "Partners get paid for the friends they invite in money, not tokens: {p}% of every payment.{s} Tap “Become a partner” to get partner status right away.",
    "partner.you": "You're a partner", "partner.you_sub": "You earn {p}% of your invited friends' payments in money.",
    "partner.earned": "Earned", "partner.earned_foot": "{p}% · from friends",
    "partner.earned_foot2": "{p}% + {s}% · friends + their friends",
    "partner.you_terms": "You're a partner: every payment by the friends you invited earns you {p}% of the amount in money, not tokens.{s} Your earnings are shown on this page. To get paid, write to support.",
    "partner.done": "Done, you're a partner! You'll now earn money instead of tokens",
    "invite.lead_partner": "Every time a friend pays, you earn {p}% of the amount in money.{s}",
    "invite.second": " Payments by people your friends invite bring you another {p}%.",
    "invite.second_title": "Friends of friends · {p}%:",
    "home.invite_sub_partner": "Earn money from every purchase they make",
    "home.invite_bonus_partner": "+{p}% in money",
    "profile.invite_sub_partner": "{p}% of each payment in money",
    "invite.text": "I turn talking-head videos into vertical reels in a couple of minutes: captions, pauses cut, 9:16 frame.",
    "profile.noname": "No name",
    "profile.language": "Language", "profile.theme": "Theme",
    "profile.season": "New Year mode",
    "hero.badge_ny": "Happy holidays!", "hero.badge_ny_em": "A video in 2 minutes",
    "profile.invite": "Invite a friend", "profile.invite_sub": "{p}% of each payment goes to your balance",
    "profile.channel": "Official channel", "profile.support": "Support",
    "profile.offer": "Public offer", "profile.privacy": "Privacy policy",
    "profile.hint_admin": "You're on the owners list: editing is free. To test payments as a regular user, remove your id from ADMIN_IDS.",
    "blocker.title": "Open from Telegram", "blocker.text": "This app runs inside the bot: tap the “Open” button in the chat.",
    "blocker.failed": "Couldn't open the app",
  },
};

const SCREENS = ["home", "invite", "studio", "edit", "editor", "cover", "videos", "tariffs", "profile"];
// Вкладки нижней панели. У них в шапке логотип, тема, уведомления и баланс;
// у вложенных экранов (монтаж, тарифы) — «назад» и название.
const ROOT_SCREENS = ["home", "invite", "studio", "videos", "profile"];
// Какая вкладка подсвечена на вложенном экране: монтаж открывают из «Студии».
const NAV_OF = { edit: "studio", cover: "studio" };
// Старые имена вкладок: бот присылает кнопки с `?screen=balance`.
const SCREEN_ALIASES = { balance: "tariffs" };

function currentLang() {
  if (state.boot && state.boot.user && I18N[state.boot.user.lang]) return state.boot.user.lang;
  const code = ((tg && tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.language_code) || navigator.language || "").toLowerCase();
  return ["ru", "uk", "be", "kk", "uz", "ky", "tg", "hy", "az"].includes(code.split("-")[0]) ? "ru" : "en";
}

function tr(key, params) {
  const lang = currentLang();
  let text = (I18N[lang] && I18N[lang][key]) ?? I18N.ru[key] ?? key;
  if (typeof text === "string" && params) {
    for (const [k, v] of Object.entries(params)) text = text.replaceAll(`{${k}}`, v);
  }
  return text;
}

function applyStaticTexts() {
  document.documentElement.lang = currentLang();
  for (const node of $$("[data-i18n]")) node.textContent = tr(node.dataset.i18n);
  for (const node of $$("[data-i18n-aria]")) node.setAttribute("aria-label", tr(node.dataset.i18nAria));
  for (const node of $$("[data-i18n-placeholder]")) node.placeholder = tr(node.dataset.i18nPlaceholder);
  if (state.music) renderMusic();
}

const state = {
  boot: null,
  preset: null,
  accent: "theme",
  options: {},
  file: null,
  // «Два видео» (`pipeline.split`): `file` — нижнее, говорящий; `topFile` —
  // верхнее, то, что показывают.
  layout: "single",
  topFile: null,
  // Ролик из нескольких видео: куски в порядке склейки, `{ file, duration,
  // thumb }`. Первый кусок — он же `file`; в «Двух видео» кусок всегда один.
  clips: [],
  // Своя музыка хранится отдельно от авто-подбора. seq отбрасывает устаревшие ответы.
  music: { own: false, status: "empty", id: null, duration: null, error: null, seq: 0, url: "", preview: null },
  busy: false,
  jobs: [],
  jobsLoaded: false,
  jobsFilter: "all",
  pollTimer: null,
  screen: null,
  history: [],
  step: 1,
  pkg: null,
  payMethod: null,
  refDays: 30,
  refs: null,
  trialTarget: null,
  trialPrompted: false,
};

// ------------------------------------------------------------------ сеть

async function api(path, { method = "GET", body, raw } = {}) {
  const headers = { Authorization: `tma ${tg ? tg.initData : ""}` };
  let payload = body;
  if (body !== undefined && !raw) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const res = await fetch(path, { method, headers, body: payload });
  let data = {};
  try { data = await res.json(); } catch (_) { /* пустой ответ */ }
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

// ------------------------------------------------------------------ мелочи

function plural(n, one, few, many) {
  const a = Math.abs(n) % 100;
  if (a >= 11 && a <= 14) return many;
  return { 1: one, 2: few, 3: few, 4: few }[a % 10] || many;
}
const videosWord = (n) => (currentLang() === "en"
  ? (Math.abs(n) === 1 ? "video" : "videos")
  : plural(n, "ролик", "ролика", "роликов"));
const tokensWord = (n) => (currentLang() === "en"
  ? (Math.abs(n) === 1 ? "token" : "tokens")
  : plural(n, "токен", "токена", "токенов"));
// «240 токенов». Баланс — в токенах, ролик стоит `boot.video_cost`.
const tokensText = (n) => `${n} ${tokensWord(n)}`;
const videoCost = () => (state.boot && state.boot.video_cost) || 1;
const fmtRub = (n) => String(n).replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0");

// Сотые ролика → «0,5» / «0.5». Бонус за друга копится дробью: 10 % от пакета
// в 5 роликов — половина ролика.
function fmtShare(hundredths) {
  const n = (hundredths || 0) / 100;
  const text = Number.isInteger(n) ? String(n) : n.toFixed(2).replace(/0+$/, "");
  return currentLang() === "ru" ? text.replace(".", ",") : text;
}

// Сотые токена со словом: «24 токена», «177 токенов», «0,5 токена» (у дроби — «токена»).
// Пробел неразрывный: «+48» не уезжает от «токенов» на другую строку.
const shareText = (hundredths) => `${fmtShare(hundredths)}\u00a0${tokensWord(hundredths % 100 ? 2 : hundredths / 100)}`;
// Первая буква имени для кружка-аватарки — целым символом: у имени с эмодзи
// `slice(0, 1)` отрезал половину суррогатной пары, и в кружке стоял «�».
const initial = (name) => (Array.from(name)[0] || "").toUpperCase();

// Копейки → «329,70 ₽», «1 099 ₽»: заработок партнёра. Копейки — только когда есть.
function fmtMoney(kopecks) {
  const k = Math.max(0, kopecks || 0);
  const cents = k % 100;
  const whole = fmtRub(Math.floor(k / 100));
  if (!cents) return `${whole}\u00a0₽`;
  return `${whole}${currentLang() === "ru" ? "," : "."}${String(cents).padStart(2, "0")}\u00a0₽`;
}

function locale() { return currentLang() === "en" ? "en-GB" : "ru-RU"; }
function fmtWhen(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const today = new Date();
  if (d.toDateString() === today.toDateString()) {
    return d.toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });
  }
  return d.toLocaleString(locale(), { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}
function fmtDate(iso) {
  return iso ? new Date(iso).toLocaleDateString(locale(), { day: "numeric", month: "short" }) : "";
}

function haptic(kind = "selection") {
  if (!tg || !tg.HapticFeedback) return;
  try {
    if (kind === "selection") tg.HapticFeedback.selectionChanged();
    else tg.HapticFeedback.notificationOccurred(kind);
  } catch (_) { /* старый клиент */ }
}

let toastTimer = null;
function toast(text) {
  const node = $("#toast");
  node.textContent = text;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 3200);
}

function hideToast() {
  clearTimeout(toastTimer);
  $("#toast").hidden = true;
}

function popup(title, message) {
  if (tg && tg.showPopup) {
    try { tg.showPopup({ title, message, buttons: [{ type: "close" }] }); return; } catch (_) { /* ниже */ }
  }
  alert(`${title}\n\n${message}`);
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of [].concat(children)) if (c) node.append(c);
  return node;
}

// Значок из спрайта в index.html.
function icon(name, size = 20, cls) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("width", size);
  svg.setAttribute("height", size);
  if (cls) svg.setAttribute("class", cls);
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

// «#0B0F14» → «11, 15, 20»: плашка превью красится той же непрозрачностью, что
// в кадре, а значит цвет нужен разобранный.
function hexToRgb(hex) {
  let v = String(hex || "#000000").replace("#", "");
  if (v.length === 3) v = [...v].map((c) => c + c).join("");
  const n = parseInt(v, 16) || 0;
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255].join(", ");
}

function fmtSize(bytes) {
  if (bytes >= 1024 * 1024 * 1024) return `${(bytes / 1024 ** 3).toFixed(1)} ${tr("size.gb")}`;
  return `${Math.max(1, Math.round(bytes / 1024 / 1024))} ${tr("size.mb")}`;
}
function fmtDuration(sec) {
  if (!isFinite(sec)) return "";
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return m ? `${m}:${String(s).padStart(2, "0")}` : `${s} ${tr("dur.s")}`;
}

function openTelegram(url) {
  if (tg && tg.openTelegramLink) tg.openTelegramLink(url);
  else window.open(url, "_blank");
}

// Ссылка из настроек сервера: адрес Telegram открывает сам Telegram, остальное — браузер.
function openLink(url) {
  // Свои страницы (`/legal/…`) приходят путём: адрес туннеля знает только сам WebView.
  if (url && url.startsWith("/")) url = new URL(url, location.href).href;
  if (/^https:\/\/t\.me\//i.test(url)) openTelegram(url);
  else if (tg && tg.openLink) tg.openLink(url);
  else window.open(url, "_blank");
}

// ------------------------------------------------------------------ тема

const THEME_KEY = "reel-theme";
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  paintTelegram();
  renderThemeSeg();
}
// Шапка и фон Telegram — цвета фона приложения: у темы и у праздника он свой.
function paintTelegram() {
  const bg = getComputedStyle(document.documentElement).getPropertyValue("--bg").trim();
  if (!tg) return;
  try { tg.setHeaderColor(bg); tg.setBackgroundColor(bg); tg.setBottomBarColor && tg.setBottomBarColor(bg); } catch (_) { /* старый клиент */ }
}
function setTheme(theme) {
  try { localStorage.setItem(THEME_KEY, theme); } catch (_) { /* не критично */ }
  applyTheme(theme);
  haptic();
}
function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem(THEME_KEY); } catch (_) { /* приватный режим */ }
  // Тёмная — основа: приложение про видео, и так его рисует образец. Светлая —
  // если человек выбрал её сам или так настроен его Telegram.
  const initial = saved || (tg && tg.colorScheme === "light" ? "light" : "dark");
  applyTheme(initial);
  for (const btn of $$("[data-theme-toggle]")) {
    btn.addEventListener("click", () => setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"));
  }
}
function renderThemeSeg() {
  const box = $("#theme-seg");
  if (!box) return;
  const now = document.documentElement.dataset.theme;
  box.replaceChildren(...[["light", "sun"], ["dark", "moon"]].map(([key, ico]) =>
    el("button", {
      type: "button", class: key === now ? "is-active" : "", "aria-label": key,
      "aria-pressed": key === now ? "true" : "false",
      onclick: () => setTheme(key),
    }, [icon(ico, 16)])));
}

// ------------------------------------------------------------------ новогодний режим

// Украшение поверх темы: снег, гирлянда под шапкой, красные главные кнопки.
// Предлагается в декабре и январе по часам телефона, включается самим
// человеком и помнится на устройстве. Весной включённый режим гаснет сам.
const SEASON_KEY = "reel-season";
function inSeason(date = new Date()) {
  const month = date.getMonth();
  return month === 11 || month === 0;
}
function seasonWanted(saved, date = new Date()) {
  return inSeason(date) && saved === "on";
}
// Снежинки: место, размер и скорость случайны, задержка отрицательная — снег
// уже идёт с первого кадра, а не начинает падать все разом с верха.
function snowflakes(count, random) {
  return Array.from({ length: count }, () => {
    const dur = 7 + random() * 11;
    return {
      left: Math.round(random() * 1000) / 10,
      size: 3 + Math.round(random() * 9),
      dur: Math.round(dur * 10) / 10,
      delay: -Math.round(random() * dur * 10) / 10,
      alpha: Math.round((0.3 + random() * 0.7) * 100) / 100,
      drift: Math.round((random() * 2 - 1) * 24),
    };
  });
}
// Лампочка — на каждом изгибе провода, изгиб около 44 px.
function garlandBulbs(width) {
  return Math.max(4, Math.round(width / 44));
}
function fillSnow() {
  const box = $("#snow");
  if (!box || box.childElementCount) return;
  box.replaceChildren(...snowflakes(28, Math.random).map((f) => {
    const flake = el("i");
    // --p — где снежинка была бы сейчас: по нему её ставит неподвижный снег
    // (без анимации, prefers-reduced-motion).
    const at = Math.round((-f.delay / f.dur) * 1000) / 10;
    flake.style.cssText = `--x:${f.left}%;--s:${f.size}px;--d:${f.dur}s;--w:${f.delay}s;--a:${f.alpha};--drift:${f.drift}px;--p:${at}%`;
    return flake;
  }));
}
function fillGarland() {
  const box = $("#garland");
  if (!box) return;
  const n = garlandBulbs(box.clientWidth || window.innerWidth);
  if (box.childElementCount === n) return;
  box.style.setProperty("--n", n);
  box.replaceChildren(...Array.from({ length: n }, (_, i) => {
    const bulb = el("i");
    bulb.style.setProperty("--i", i);
    return bulb;
  }));
}
function applySeason(on) {
  const root = document.documentElement;
  if (on) root.dataset.season = "ny";
  else delete root.dataset.season;
  if (on) { fillSnow(); fillGarland(); }
  const sw = $("#season-switch");
  if (sw) sw.checked = on;
  paintTelegram();
}
function setSeason(on) {
  try { localStorage.setItem(SEASON_KEY, on ? "on" : "off"); } catch (_) { /* не критично */ }
  applySeason(on);
  haptic();
}
function initSeason() {
  const available = inSeason();
  const row = $("#season-row");
  if (row) row.hidden = !available;
  if (!available) return;
  let saved = null;
  try { saved = localStorage.getItem(SEASON_KEY); } catch (_) { /* приватный режим */ }
  applySeason(seasonWanted(saved));
  const sw = $("#season-switch");
  if (sw) sw.addEventListener("change", () => setSeason(sw.checked));
  window.addEventListener("resize", () => {
    if (document.documentElement.dataset.season) fillGarland();
  });
}

// ------------------------------------------------------------------ превью субтитров

// Шрифты превью объявляются по списку из /api/bootstrap: их несколько, и
// зашитый в css один означал бы, что чип выбора показывает чужой шрифт.
// Диапазон весов — тот же, что в рендере и в линейке замеров: один файл
// закрывает весь диапазон, и браузер не синтезирует жирность.
function declareFonts() {
  const faces = new Map();
  for (const p of state.boot.presets || []) {
    if (p.font_file && p.font) faces.set(p.font_file, p.font);
    // Второй шрифт темы — им набрано выделенное слово.
    if (p.accent_font) faces.set(p.accent_font.file, p.accent_font.family);
  }
  // На каждое семейство ДВА объявления с одним именем и разными наборами
  // символов. Браузер выбирает файл по тому, что реально на экране:
  //
  //   лента («Аа» и латинские названия тем) → урезанный файл, 8-19 КБ;
  //   превью (русская фраза)                → полный, и только для выбранного.
  //
  // Это снимает главную причину, по которой лента выглядела одинаковой:
  // восемнадцать полных файлов — 1406 КБ в gzip и 25 секунд по туннелю
  // (замер), и всё это время образцы рисуются одним системным шрифтом.
  // Восемнадцать урезанных весят 280 КБ на всех.
  //
  // Урезанный объявлен ВТОРЫМ: при пересечении наборов побеждает последний,
  // и буквы ленты берутся из маленького файла, а не из полного.
  const range = state.boot.font_ui_range;
  const css = [...faces].flatMap(([file, family]) => {
    const face = (src, extra) => `@font-face{font-family:"${family}";` +
      `src:url("${src}") format("truetype");font-weight:1 1000;font-display:swap;${extra}}`;
    const full = face(`/fonts/${file}`, "");
    return range ? [full, face(`/fonts/ui/${file}`, `unicode-range:${range};`)] : [full];
  }).join("\n");
  const tag = document.getElementById("font-faces") || el("style", { id: "font-faces" });
  tag.textContent = css;
  if (!tag.parentNode) document.head.appendChild(tag);

  // Просим файлы СРАЗУ, не дожидаясь, пока их потребует текст на экране.
  //
  // `@font-face` грузится лениво: пока лента выбора не нарисована, ни один
  // файл не запрошен. А рисуется она на шаге 2 — и первые секунды все
  // восемнадцать образцов показываются одним системным шрифтом, то есть
  // выглядят одинаково (замерено: ширина «Аа» у всех 25.2 px, через две
  // секунды — от 20.7 до 37.4). Здесь же загрузка начинается на первом
  // экране и идёт, пока человек выбирает видео.
  //
  if (!document.fonts) return;
  if (range) {
    // Просим ПОИМЕННО урезанные начертания, а не семейства.
    //
    // `document.fonts.load("21px \"X\"")` грузит ВСЕ подходящие начертания
    // семейства, а полное подходит к любому тексту — замерено: скачивались и
    // 17 урезанных, и 17 полных, то есть 3.2 МБ вместо 280 КБ, вдвое хуже,
    // чем было. Поэтому идём по самим объявлениям и будим только те, у
    // которых задан диапазон: полные браузер дотянет сам, когда превью
    // наберёт русскую фразу, и только для выбранного шрифта.
    for (const face of document.fonts) {
      if (face.unicodeRange && face.unicodeRange !== "U+0-10FFFF" && face.status === "unloaded") {
        face.load().catch(() => { /* нет файла — останется запасной */ });
      }
    }
    return;
  }
  // Сервер урезанных начертаний не отдаёт (старее приложения — так бывает,
  // когда статика уехала, а Python ещё нет). Тогда будим полные: ждать их
  // по-прежнему долго, но лента хотя бы не стоит одинаковой, пока человек
  // выбирает видео.
  //
  // Эта ветка не запасная вежливость, а починка: пока условие стояло на
  // `range`, при старом сервере не грузилось НИЧЕГО, и ранняя загрузка —
  // уже выложенная — в бою не работала.
  for (const family of new Set(faces.values())) {
    document.fonts.load(`21px "${family}"`).catch(() => { /* нет файла — останется запасной */ });
  }
}

function activePreset() {
  return (state.boot.presets || []).find((x) => x.name === state.preset) || null;
}

function activeThemeFamily() {
  const p = activePreset();
  return (p && p.font) || "Montserrat ExtraBold";
}


// Цвет выделения: выбранный, а иначе — задуманный темой.
function activeAccent() {
  const chosen = (state.boot.accents || []).find((a) => a.key === state.accent);
  const p = activePreset();
  return (chosen && chosen.color) || (p ? p.colors.accent : "#F3D28F");
}

const preview = {
  timer: null,
  paused: false,
  step: 0,
  script() {
    const title = (activePreset() || {}).title || "Glass";
    const [a1, a2, big1, a3, a4] = tr("preview.s1");
    const [b1, b2, big2] = tr("preview.s2");
    const [c1, c2, big3, c3] = tr("preview.s3");
    return [
      { small: [a1, a2], big: big1, after: [a3, a4, title] },
      { small: [b1, b2], big: big2, after: [] },
      { small: [c1, c2], big: big3, after: [c3] },
    ];
  },
  // Кегль превью — не вкус, а пересчёт: пиксели кадра 1920 в пиксели карточки.
  // Поэтому мелкая тема (Widescreen, 46 px) здесь и выглядит мелкой, а крупная
  // (Heavyweight, 109) занимает полкадра — как и будет в ролике.
  //
  size(p) {
    const k = ($("#preview").clientHeight || 620) / 1920;
    return { k, base: p.size * k };
  },
  place(box, p, k) {
    box.style.top = "auto";
    box.style.bottom = "auto";
    box.style.transform = "none";
    if (p.position === "bottom") box.style.bottom = `${Math.round(p.margin * k)}px`;
    else if (p.position === "top") box.style.top = `${Math.round(p.margin * k)}px`;
    else { box.style.top = "50%"; box.style.transform = "translateY(-50%)"; }
  },
  render() {
    const box = $("#preview-caption");
    const p = activePreset();
    if (!p) return;
    const accent = activeAccent();
    const tx = (w) => (p.uppercase ? w.toUpperCase() : w);
    const scenes = this.script();
    const scene = scenes[Math.floor(this.step / 10) % scenes.length];
    const shown = this.step % 10; // 0..9: слова загораются по одному, потом блок гаснет
    const { k, base } = this.size(p);

    this.fx(Math.floor(this.step / 10) % scenes.length, shown, accent);
    box.replaceChildren();
    box.style.color = p.colors.text;
    box.style.fontSize = `${base}px`;
    box.style.lineHeight = p.line_height;
    box.style.letterSpacing = `${p.letter_spacing}em`;
    // Зазор между словами — число темы (пробел шрифта + разрядка + поправка),
    // то же, которым ролик раскладывает строку.
    if (typeof p.word_gap === "number") box.style.setProperty("--word-gap", `${p.word_gap}em`);
    box.style.setProperty("--cap-font", `"${activeThemeFamily()}"`);
    this.place(box, p, k);
    // Движение берётся у темы, а не зашито в стили: иначе превью обещает одно,
    // а рендер делает другое — ровно так и было, пока слово в ролике включалось
    // за кадр, а здесь плавно проявлялось.
    const motion = p.motion || {};
    box.style.setProperty("--cap-in", `${motion.word_in_ms || 0}ms`);
    box.style.setProperty("--cap-rise", `${motion.word_rise_em || 0}em`);
    box.style.setProperty("--cap-blur", `${motion.word_blur_em || 0}em`);

    let i = 0;
    const word = (w, size, color, family) => {
      const on = shown >= 1 && i < shown && shown < 9;
      i += 1;
      return el("span", {
        class: `cap-word${on ? " on" : ""}`,
        text: tx(w),
        style: `font-size:${size}px${color ? `;color:${color}` : ""}` +
          // `calt` выключен так же, как в ролике (Captions.tsx): превью
          // обязано показать те же формы букв, что будут в кадре.
          (family ? `;font-family:"${family}", system-ui, sans-serif;font-feature-settings:"calt" 0` : ""),
      });
    };
    // Второй шрифт темы — у выделенного слова.
    const pair = p.accent_font || null;
    const bigSize = base * (p.accent_scale || 1) * (pair ? pair.scale || 1 : 1);
    // Плашка — та же, что у блока в кадре: цвет, непрозрачность, радиус и
    // паддинги темы. У тем, где она приходит только над светлым фоном
    // (`opacity: 0`), в превью её и нет — фон карточки тёмный.
    const plate = el("div", { class: "cap-plate" });
    const panel = p.panel || {};
    let plateX = 0;
    if (panel.enabled && panel.opacity > 0) {
      plateX = Math.round(panel.padding_x * k);
      plate.style.background = `rgba(${hexToRgb(panel.color)}, ${panel.opacity})`;
      plate.style.padding = `${Math.round(panel.padding_y * k)}px ${plateX}px`;
      plate.style.borderRadius = `${Math.round(panel.radius * k)}px`;
    }
    plate.append(el("div", { class: "cap-line" }, scene.small.map((w) => word(w, base))));
    plate.append(el("div", { class: "cap-line" }, [word(scene.big, bigSize, accent, pair && pair.family)]));
    if (scene.after.length) {
      plate.append(el("div", { class: "cap-line" }, scene.after.map((w) => word(w, base))));
    }
    box.append(plate);

    // Строка ужимается под ширину превью, как в рендере (С1): слово «СУБТИТРОВ»
    // капсом в Bold иначе вылезает за края карточки.
    //
    // Паддинг плашки вычитается ЯВНО. Раньше тут стояло
    // `plate.offsetWidth - plate.clientWidth`, но clientWidth паддинг уже
    // включает: разность даёт рамку, а её у плашки нет — то есть вычиталось
    // всегда ноль. На единственной теме с видимой плашкой (Notebook) строка,
    // которая шире её внутренней коробки, проверку проходила и вылезала
    // словами за подложку.
    const room = box.clientWidth - 2 * plateX;
    for (const line of plate.children) {
      // Ширина строки — от левого края первого слова до правого края
      // последнего. `scrollWidth` у строки по центру считает только то, что
      // вылезло ВПРАВО: левая половина перебора терялась, строка ужималась
      // вдвое меньше нужного и первой буквой уходила за край кадра.
      const first = line.firstElementChild, last = line.lastElementChild;
      const width = first ? last.getBoundingClientRect().right - first.getBoundingClientRect().left : 0;
      const over = width / room;
      if (room > 0 && over > 1) {
        for (const w of line.children) {
          const size = parseFloat(getComputedStyle(w).fontSize);
          w.style.fontSize = `${Math.floor(size / over)}px`;
        }
      }
    }
    $("#preview-tag").textContent = p.label || p.title;
  },
  // Приёмы на демо-кадре: что включено галочками, то и видно. Сцена 1 — стикер и
  // плашка графики, сцена 2 — смена фона, сцена 3 — картинка-вставка. Это
  // обещание «примерно так», а не раскладка ролика: место и время графики в
  // настоящем ролике выбирает модель.
  fx(scene, shown, accent) {
    const root = $("#preview");
    const o = state.options || {};
    const split = state.layout === "split";
    const on = (cls, yes) => root.classList.toggle(cls, !!yes);
    const mid = shown >= 2 && shown <= 8;
    root.style.setProperty("--pv-accent", accent);
    on("fx-sticker", !split && o.visuals && scene === 0 && mid);
    on("fx-backdrop", !split && o.visuals && o.backdrop && scene === 1 && shown >= 1 && shown <= 8);
    on("fx-card", !split && o.broll && scene === 2 && shown >= 3 && shown <= 7);
    on("fx-progress", !split && o.progress);
    on("fx-music", o.music);
    on("fx-nocap", o.captions === false);
    const total = 30;
    $("#pv-progress-fill").style.width = `${Math.round(((this.step % total) + 1) / total * 100)}%`;
  },
  tick() {
    this.step += 1;
    this.render();
  },
  start() {
    clearInterval(this.timer);
    // При сокращённом движении кадр собирается один раз и стоит: мигание слов
    // раз в 280 мс — ровно то, от чего эта настройка защищает.
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      this.step = 5;
      this.render();
      return;
    }
    this.timer = setInterval(() => { if (!this.paused) this.tick(); }, 280);
    this.render();
  },
  stop() {
    clearInterval(this.timer);
    this.timer = null;
  },
  toggle() {
    this.paused = !this.paused;
    $("#preview").classList.toggle("is-paused", this.paused);
    $("#preview-play").setAttribute("aria-label", tr(this.paused ? "preview.play" : "preview.pause"));
  },
};

// Превью живёт только на втором шаге монтажа. У спрятанного `display:none`
// высота равна нулю, масштаб уходил на запасные 620, и на возврате кадр на
// четверть секунды показывал субтитр в полтора раза крупнее, с неужатыми
// строками. Заодно это 3.6 перерисовки в секунду, которые шли бы вечно.
function syncPreview() {
  if (state.screen === "edit" && state.step === 2 && !document.hidden) preview.start();
  else preview.stop();
}

// ------------------------------------------------------------------ экран «Монтаж», шаг 2

// Лента перерисовывается целиком, поэтому к активному элементу прокручиваемся
// уже ПОСЛЕ замены: старый узел к этому моменту не в документе.
//
// Двигаем САМУ ленту, а не зовём scrollIntoView: тот бы потянул и страницу по
// вертикали, а на открытии приложения это прыжок экрана ещё до первого
// касания.
// Вызывается ОДИН раз — когда шаг оформления открывается. Позже лента сама не
// ездит никогда: человек уже листает её и целится в плитку, а самоходная лента
// уводит плитку из-под пальца.
function scrollToActive(box) {
  const active = box.querySelector(".is-active");
  if (!active || box.scrollWidth <= box.clientWidth) return;
  const a = active.getBoundingClientRect();
  const b = box.getBoundingClientRect();
  jumpTo(box, box.scrollLeft + a.left - b.left - (b.width - a.width) / 2);
  // Дальше держим на месте именно выбранную плитку: шрифты ещё едут.
  pinAnchor(box, [...box.children].indexOf(active));
}

// Поставить ленту в точку мгновенно. У ленты в CSS плавная прокрутка, и обычное
// присваивание `scrollLeft` превращается в езду; `behavior: "instant"` знают
// не все клиенты. Встроенный стиль выключает плавность наверняка и везде.
function jumpTo(box, left) {
  const was = box.style.scrollBehavior;
  box.style.scrollBehavior = "auto";
  box.scrollLeft = left;
  box.style.scrollBehavior = was;
}

// ЯКОРЬ ЛЕНТЫ. Подписи плиток набраны шрифтами тем, а шрифты приезжают не
// сразу — по туннелю секундами. Каждый приехавший шрифт меняет ширину своей
// плитки, и всё, что правее, сдвигается: человек нажал на стиль, а лента ещё
// несколько секунд ползёт под пальцем (замер с медленными шрифтами: 49 px за
// шесть секунд). Поэтому у ленты есть якорь — плитка, которая обязана стоять
// на месте, — и на каждое изменение ширины плиток прокрутка поправляется так,
// чтобы якорь не сдвинулся. Поправка идёт из ResizeObserver, то есть до
// отрисовки кадра: сдвига на экране нет вовсе.
//
// Якорь — плитка, на которую нажали (или выбранная при открытии шага), пока
// она видна; ушла из вида — самая левая видимая.
const stripAnchors = new WeakMap();

function anchorOf(box, pinned) {
  const b = box.getBoundingClientRect();
  const kids = box.children;
  const at = (i) => {
    const r = kids[i].getBoundingClientRect();
    return r.right > b.left + 1 && r.left < b.right - 1 ? { index: i, x: r.left - b.left, pinned } : null;
  };
  if (pinned !== null && pinned >= 0 && pinned < kids.length) {
    const held = at(pinned);
    if (held) return held;
  }
  for (let i = 0; i < kids.length; i++) {
    const seen = at(i);
    if (seen) return { ...seen, pinned: null };
  }
  return null;
}

function pinAnchor(box, index) {
  const anchor = anchorOf(box, index);
  if (anchor) stripAnchors.set(box, anchor);
  else stripAnchors.delete(box);
}

// Лента прокручена пальцем или стрелкой: якорь тот же, место — новое.
//
// Собственную поправку (`holdAnchor`) сюда не пускаем: прокрутка округляется
// до долей пикселя, и перезапись места после каждой поправки копила бы эту
// ошибку — десять приехавших шрифтов сдвигали плитку на шесть пикселей.
function saveAnchor(box) {
  const was = stripAnchors.get(box);
  if (was && was.heldAt === box.scrollLeft) return;
  pinAnchor(box, was ? was.pinned : null);
}

// Плитки сменили ширину: вернуть якорь туда, где он стоял.
function holdAnchor(box) {
  const anchor = stripAnchors.get(box);
  const kid = anchor && box.children[anchor.index];
  if (!kid) return;
  const drift = kid.getBoundingClientRect().left - box.getBoundingClientRect().left - anchor.x;
  if (Math.abs(drift) < 0.5) return;
  jumpTo(box, box.scrollLeft + drift);
  anchor.heldAt = box.scrollLeft;
}

const pillWatch = new WeakMap();
function watchPills(box) {
  if (!window.ResizeObserver) return;
  let watch = pillWatch.get(box);
  if (!watch) {
    watch = new ResizeObserver(() => holdAnchor(box));
    pillWatch.set(box, watch);
  }
  watch.disconnect();
  for (const kid of box.children) watch.observe(kid);
}

// Стрелки ленты видны, только когда в их сторону есть куда листать: стрелка
// «назад» на самом начале ленты обещала бы то, чего нет. Пересчитываются на
// прокрутке, на смене размера и после каждой перерисовки ленты — ширина
// таблеток меняется с языком и с загрузкой шрифтов тем.
function syncArrows(strip) {
  const track = strip.querySelector(".strip__track");
  const max = track.scrollWidth - track.clientWidth;
  const prev = max > 2 && track.scrollLeft > 2;
  const next = max > 2 && track.scrollLeft < max - 2;
  strip.querySelector(".strip__arrow--prev").hidden = !prev;
  strip.querySelector(".strip__arrow--next").hidden = !next;
  strip.classList.toggle("has-prev", prev);
  strip.classList.toggle("has-next", next);
}
function syncAllArrows() {
  for (const strip of $$(".strip")) syncArrows(strip);
}
function initStrips() {
  for (const strip of $$(".strip")) {
    const track = strip.querySelector(".strip__track");
    track.addEventListener("scroll", () => { syncArrows(strip); saveAnchor(track); }, { passive: true });
    for (const btn of strip.querySelectorAll(".strip__arrow")) {
      btn.addEventListener("click", () => {
        haptic();
        const step = Math.max(160, track.clientWidth * 0.7) * Number(btn.dataset.dir);
        try { track.scrollBy({ left: step, behavior: "smooth" }); } catch (_) { track.scrollLeft += step; }
      });
    }
    if (window.ResizeObserver) new ResizeObserver(() => syncArrows(strip)).observe(track);
  }
}

// Подпись таблетки. У темы с парой шрифтов последнее слово подписи набрано
// вторым шрифтом — пара видна ещё в ленте, до нажатия.
function pillName(p) {
  const label = p.uppercase ? (p.label || p.title).toUpperCase() : (p.label || p.title);
  const attrs = {
    class: `style-pill__name${p.uppercase ? " is-caps" : ""}`,
    style: `font-family:"${p.font}", system-ui, sans-serif;letter-spacing:${p.letter_spacing}em`,
  };
  const cut = label.lastIndexOf(" ");
  if (!p.accent_font || cut < 0) return el("span", { ...attrs, text: label });
  return el("span", attrs, [
    el("span", { text: label.slice(0, cut + 1) }),
    el("span", {
      class: "style-pill__accent",
      text: label.slice(cut + 1),
      style: `font-family:"${p.accent_font.family}", system-ui, sans-serif`,
    }),
  ]);
}

// Перерисовать ленту, не сдвинув её: после выбора лента обязана стоять там,
// где её оставил палец. Раньше она сама ехала, ставя выбранное по центру, —
// человек тянулся к соседней таблетке, а та уезжала из-под пальца.
// `scrollLeft` присваивается напрямую и мгновенно: у ленты в CSS плавная
// прокрутка, и обычное присваивание превратилось бы в ту же езду.
function keepScroll(box, redraw) {
  const left = box.scrollLeft;
  redraw();
  if (box.scrollLeft !== left) jumpTo(box, left);
  // Плитки новые — следим за шириной уже их. Якорь — выбранная плитка: на неё
  // только что нажали, и уехать из-под пальца она не должна.
  pinAnchor(box, [...box.children].findIndex((kid) => kid.classList.contains("is-active")));
  watchPills(box);
}

function renderPresets() {
  const box = $("#preset-tabs");
  keepScroll(box, () => box.replaceChildren(...state.boot.presets.map((p) =>
    el("button", {
      class: `style-pill${p.name === state.preset ? " is-active" : ""}`,
      type: "button",
      // Не «вкладка»: панели у неё нет, и скринридер обещал бы то, чего нет.
      // Это выбор одного из многих — радиогруппа.
      role: "radio",
      title: `${p.label || p.title} · ${p.title}`,
      "aria-checked": p.name === state.preset ? "true" : "false",
      onclick: () => {
        state.preset = p.name;
        haptic();
        renderPresets();
        renderAccents();
        preview.render();
      },
    }, [
      // Таблетка — это образец: подпись набрана шрифтом темы и её регистром.
      // Семнадцать одинаково набранных подписей ничего не говорили бы о том,
      // чем темы отличаются. Текст — понятная подпись («Крупные субтитры»), а
      // не название темы: «Chisel» тому, кто видит её впервые, не говорит ничего.
      pillName(p),
    ]))));
  syncArrows(box.parentNode);
}

function renderAccents() {
  const p = activePreset();
  const box = $("#accent-chips");
  keepScroll(box, () => box.replaceChildren(...state.boot.accents.map((a) =>
    el("button", {
      class: `swatch${a.key === state.accent ? " is-active" : ""}`,
      type: "button",
      role: "radio",
      "aria-checked": a.key === state.accent ? "true" : "false",
      title: a.title,
      onclick: () => {
        state.accent = a.key;
        haptic();
        renderAccents();
        preview.render();
      },
    }, [
      el("i", { class: "swatch__dot", style: `background:${a.color || (p ? p.colors.accent : "#F3D28F")}` }),
      el("span", { class: "swatch__name", text: a.title }),
    ]))));
  syncArrows($("#accent-chips").parentNode);
}

function renderOptions() {
  for (const input of $$("[data-option]")) input.checked = !!state.options[input.dataset.option];
  renderCut();
  renderLayout();
  renderMode();
  renderMusic();
}

// Ролик по описанию: текст человека читает модель на сервере (`/api/wish`) и
// возвращает настройки. Они встают в те же галочки, тему и цвет, что человек
// ставит руками, — ничего скрытого, кроме пожелания режиссёру (`options.wish`),
// и оно показано строкой «понял так».
const wish = { busy: false, got: null };

// Способ настройки: описать ИИ или включить руками. Открыт один, второй свёрнут;
// настройки у них общие — то, что поставил ИИ, стоит и во «Вручную». Выбор
// помнится между заходами.
const MODE_KEY = "reelbot:setup-mode";

const MODES = [["look", "mode.look"], ["ai", "mode.ai"], ["manual", "mode.manual"]];

// Без шаблонов на сервере (старый сервер, ни одной их темы) вкладки «Шаблон» нет.
function hasLooks() { return !!(state.boot && state.boot.looks && state.boot.looks.length); }

function loadMode() {
  let saved = null;
  try { saved = localStorage.getItem(MODE_KEY); } catch (_) { /* приватный режим */ }
  if (saved === "manual" || saved === "ai") return saved;
  return hasLooks() ? "look" : "ai";
}

// Шаблон монтажа: тема, цвет и галочки встают разом, а ключ едет с роликом —
// по нему сервер берёт вид картинок и подачу для режиссёра (`core/looks.py`).
// Повторное нажатие снимает шаблон; выставленные им настройки остаются.
function applyLook(look) {
  if (state.options.look === look.key) {
    state.options.look = "";
  } else {
    state.options.look = look.key;
    if (state.boot.presets.some((p) => p.name === look.preset)) state.preset = look.preset;
    if (state.boot.accents.some((a) => a.key === look.accent)) state.accent = look.accent;
    for (const [key, value] of Object.entries(look.switches || {})) {
      if (key in state.options && typeof value === "boolean") state.options[key] = value;
    }
    toast(tr("looks.on", { name: look.title }));
  }
  haptic("success");
  renderLooks();
  renderOptions();
  preview.render();
}

function renderLooks() {
  if (!hasLooks()) return;
  $("#looks-list").replaceChildren(...state.boot.looks.map((look) => {
    const on = state.options.look === look.key;
    const [bg, ink] = look.swatch || ["#15171C", "#FFFFFF"];
    return el("button", {
      type: "button", role: "radio", class: `look${on ? " is-active" : ""}`,
      "aria-checked": on ? "true" : "false",
      onclick: () => applyLook(look),
    }, [
      el("span", { class: "look__swatch", style: `background:${bg};color:${ink}`, text: "Aa", "aria-hidden": "true" }),
      el("span", { class: "look__text" }, [
        el("b", { class: "look__title", text: look.title }),
        el("span", { class: "look__blurb", text: look.blurb }),
      ]),
    ]);
  }));
}

function renderMode() {
  let mode = state.mode || (state.mode = loadMode());
  if (mode === "look" && !hasLooks()) mode = state.mode = "ai";
  $("#mode-seg").replaceChildren(...MODES.filter(([value]) => value !== "look" || hasLooks()).map(([value, key]) =>
    el("button", {
      type: "button", role: "radio", class: value === mode ? "is-active" : "",
      "aria-checked": value === mode ? "true" : "false", text: tr(key),
      onclick: () => {
        if (state.mode === value) return;
        state.mode = value;
        try { localStorage.setItem(MODE_KEY, value); } catch (_) { /* приватный режим */ }
        haptic();
        renderMode();
      },
    })));
  $("#wish-card").hidden = mode !== "ai";
  $("#looks-card").hidden = mode !== "look";
  if (mode === "look") renderLooks();
  const manual = $("#manual-group");
  const opened = manual.hidden && mode === "manual";
  manual.hidden = mode !== "manual";
  // Ленты стилей и цветов меряются только видимыми: у свёрнутой группы ширина
  // нулевая, поэтому после раскрытия они рисуются заново.
  if (opened) { renderPresets(); renderAccents(); }
}

function renderWish() {
  const btn = $("#wish-go");
  btn.disabled = wish.busy;
  btn.textContent = tr(wish.busy ? "wish.busy" : "wish.go");
  const box = $("#wish-result");
  const got = wish.got;
  box.hidden = !got;
  if (!got) return;
  const parts = [];
  if (got.summary.length) parts.push(el("div", {}, [el("b", { text: `${tr("wish.got")} ` }), got.summary.join(", ")]));
  if (got.unsupported.length) parts.push(el("div", { class: "is-cant" }, [el("b", { text: `${tr("wish.cant")} ` }), got.unsupported.join(", ")]));
  if (!parts.length) parts.push(el("div", { class: "is-cant", text: tr("wish.same") }));
  box.replaceChildren(...parts);
}

async function applyWish() {
  if (wish.busy) return;
  const text = $("#wish-text").value.trim();
  if (!text) { haptic("warning"); toast(tr("wish.empty")); return; }
  wish.busy = true;
  renderWish();
  try {
    const got = await api("/api/wish", {
      method: "POST",
      body: { text, preset: state.preset, options: { ...state.options, accent: state.accent } },
    });
    for (const [key, value] of Object.entries(got.options)) {
      if (typeof value === "boolean" && key in state.options) state.options[key] = value;
    }
    state.options.wish = got.wish || "";
    if (state.boot.presets.some((p) => p.name === got.preset)) state.preset = got.preset;
    state.accent = got.accent || state.accent;
    wish.got = got;
    haptic("success");
    renderPresets();
    renderAccents();
    renderOptions();
    preview.render();
  } catch (e) {
    haptic("warning");
    popup(tr("err.title"), e.message);
  } finally {
    wish.busy = false;
    renderWish();
  }
}

// Какие переключатели видны. Сервер прислал те, что у него что-то меняют
// (`boot.switches`): галочка, которая ничего не меняет, хуже отсутствующей. А в
// «Двух видео» нет картинок по смыслу, графики, переходов и полосы прогресса —
// верхнюю половину человек показывает сам (`data-single-only` в разметке).
// Карточка, в которой не осталось ни одной строки, прячется целиком.
function renderSwitches() {
  const split = state.layout === "split";
  const live = state.boot && state.boot.switches;
  for (const card of $$(".card.options")) {
    let shown = 0;
    for (const row of card.querySelectorAll(".toggle-row")) {
      const key = row.querySelector("[data-option]").dataset.option;
      row.hidden = (!!live && !live.includes(key)) || (split && row.hasAttribute("data-single-only"));
      if (!row.hidden) shown += 1;
    }
    card.hidden = shown === 0;
  }
}

// Раскладка кадра — выбор из двух, как нарезка. Помнится между заходами: кто
// снимает ролики «сверху товар, снизу я», снимает их подряд.
const LAYOUT_KEY = "reelbot:layout";

function loadLayout() {
  try { return localStorage.getItem(LAYOUT_KEY) === "split" ? "split" : "single"; } catch (_) { return "single"; }
}

function renderLayout() {
  const split = state.layout === "split";
  $("#layout-seg").replaceChildren(...[["single", "layout.single"], ["split", "layout.split"]].map(([value, key]) =>
    el("button", {
      type: "button", role: "radio", class: value === state.layout ? "is-active" : "",
      "aria-checked": value === state.layout ? "true" : "false", text: tr(key),
      onclick: () => {
        if (state.busy || state.layout === value) return;
        state.layout = value;
        try { localStorage.setItem(LAYOUT_KEY, value); } catch (_) { /* не критично */ }
        haptic();
        renderLayout();
      },
    })));
  $("#split-frame").classList.toggle("is-split", split);
  $("#top-dropzone").hidden = !split;
  $("#drop-empty-title").textContent = tr(split ? "split.bottom_title" : "cta.choose");
  $("#drop-role").textContent = tr("split.bottom_sub");
  $("#drop-role").hidden = !split;
  $("#drop-role-chip").hidden = !split;
  $("#s1-lead").textContent = tr(split ? "edit.s1_lead_split" : (maxClips() > 1 ? "edit.s1_lead" : "edit.s1_lead_one"));
  // Два файла в чат с ботом не отправить.
  $("#send-in-chat").hidden = split;
  renderSwitches();
  // В «Двух видео» снизу одно видео: остальные куски откладываются (а не
  // теряются молча) и возвращаются в список, когда режим снова «Одно видео».
  if (split && state.clips.length > 1) {
    state.stashedClips = state.clips.slice(1);
    state.clips.length = 1;
    toast(tr("clips.stashed", { n: state.stashedClips.length }));
  } else if (!split && state.stashedClips && state.stashedClips.length) {
    if (state.clips.length) state.clips.push(...state.stashedClips.slice(0, maxClips() - state.clips.length));
    state.stashedClips = [];
  }
  renderClips();
  renderNext();
  renderCta();
  syncUploads();
}

// Готово ли к монтажу: в «Двух видео» нужны оба файла.
function ready() {
  return !!state.file && (state.layout !== "split" || !!state.topFile);
}

// Какое поле открыть, если файла не хватает.
function missingInput() {
  return $(!state.file ? "#file-input" : "#top-input");
}

// ------------------------------------------------------------------ экран «Монтаж», шаг 1

// Нарезка — выбор из двух, а не тумблер: на образце это режимы, и «без
// нарезки» читается как осознанный выбор, а не забытая галочка. Третьего
// режима нет, пока пайплайн его не умеет (`core.options`).
function renderCut() {
  const box = $("#cut-seg");
  const on = !!state.options.cut;
  box.replaceChildren(...[[true, "cut.on"], [false, "cut.off"]].map(([value, key]) =>
    el("button", {
      type: "button", role: "radio", class: value === on ? "is-active" : "",
      "aria-checked": value === on ? "true" : "false", text: tr(key),
      onclick: () => { state.options.cut = value; haptic(); renderCut(); },
    })));
  $("#cut-hint").textContent = tr(on ? "cut.on_hint" : "cut.off_hint");
}

function renderLimits() {
  const l = state.boot.limits;
  // Под «Выбрать видео» — что видео можно несколько; сами пределы длины и
  // размера живут в «Требованиях к видео». Сервер склейку не умеет — пределы.
  const notice = $("#trial-upload-notice");
  notice.hidden = !!state.boot.user.clean_export_unlocked;
  const starter = cheapestTrialPackage();
  notice.textContent = starter && starter.p.starter
    ? tr("trial.preupload_starter", { price: starter.label, n: starter.p.tokens }) : tr("trial.preupload");
  $("#drop-limits").textContent = maxClips() > 1
    ? tr("edit.drop_many")
    : tr("edit.limits", { mb: l.max_upload_mb, min: l.min_seconds, max: l.max_minutes });
  const longHint = $("#long-video-hint");
  longHint.hidden = !l.long_video_seconds || l.max_minutes * 60 <= l.long_video_seconds;
  if (!longHint.hidden) longHint.textContent = tr("req.long_video", { min: l.long_video_seconds / 60, mb: l.long_video_max_mb });
}

// Поля загрузки: нижнее (говорящий, оно же единственное в обычном режиме) и
// верхнее режима «Два видео».
const SLOTS = {
  bottom: { key: "file", zone: "#dropzone", thumb: "#drop-thumb", title: "#drop-title", sub: "#drop-sub", input: "#file-input", remove: "#drop-remove" },
  top: { key: "topFile", zone: "#top-dropzone", thumb: "#top-thumb", title: "#top-title", sub: "#top-sub", input: "#top-input", remove: "#top-remove" },
};

// Сколько видео склеивается в один ролик. Число даёт сервер (`pipeline.join`).
function maxClips() {
  return (state.boot && state.boot.limits.max_clips) || 1;
}

function clipOf(file) {
  return state.clips.find((c) => c.file === file);
}

// Длина ролика считается по всем кускам вместе: сервер проверяет её так же.
function warnTotalLength() {
  const lim = state.boot.limits;
  if (!state.clips.length || state.clips.some((c) => !isFinite(c.duration))) return;
  const total = state.clips.reduce((n, c) => n + c.duration, 0);
  if (total > lim.max_minutes * 60 + 1) toast(tr("file.too_long", { max: lim.max_minutes }));
  else if (state.clips.length === 1 && total < lim.min_seconds) toast(tr("file.too_short", { min: lim.min_seconds }));
  else if (lim.long_video_seconds && total > lim.long_video_seconds &&
      wantedFiles().reduce((n, file) => n + file.size, 0) > lim.long_video_max_mb * 1024 * 1024)
    toast(tr("file.long_video_size", { min: lim.long_video_seconds / 60, mb: lim.long_video_max_mb }));
}

// Добавить видео в ролик. В «Двух видео» кусок один — новый заменяет прежний.
function addClips(files) {
  if (!files.length) return;
  if (state.layout === "split") { setFile(files[0]); return; }
  const first = !state.clips.length;
  for (const file of files) {
    if (state.clips.length >= maxClips()) { toast(tr("clips.max", { n: maxClips() })); break; }
    const clip = { file, duration: NaN, thumb: "" };
    state.clips.push(clip);
    // Первый кусок осматривает `setFile` — он же держит поле «Двух видео».
    if (state.clips[0] === clip) continue;
    inspectVideo(file, () => state.clips.includes(clip), (d) => {
      clip.duration = d;
      renderClips();
      warnTotalLength();
    }, (dataUrl) => { clip.thumb = dataUrl; renderClips(); });
  }
  if (first) setFile(state.clips[0].file);
  else { renderClips(); renderCta(); syncUploads(); }
}

function removeClip(index) {
  state.clips.splice(index, 1);
  const head = state.clips[0] ? state.clips[0].file : null;
  // Убрали первый — его место занимает следующий, и поле «Двух видео» должно
  // показывать уже его.
  if (state.file !== head) setFile(head);
  else { renderClips(); renderCta(); syncUploads(); }
}

// Список видео показан вместо поля выбора, как только выбрано хотя бы одно. В
// «Двух видео» списка нет: там два поля в рамке кадра.
function renderClips() {
  const show = state.layout !== "split" && state.clips.length > 0;
  $("#clips").hidden = !show;
  $("#dropzone").hidden = show;
  if (!show) return;
  const n = state.clips.length;
  $("#clips-title").textContent = tr("clips.title", { n });
  const known = state.clips.every((c) => isFinite(c.duration));
  const total = state.clips.reduce((sum, c) => sum + (c.duration || 0), 0);
  $("#clips-total").textContent = known ? tr("clips.total", { t: fmtDuration(total) }) : "";
  $("#clips-list").replaceChildren(...state.clips.map((clip, i) => {
    const thumb = el("span", { class: `clip__thumb${clip.thumb ? " has-image" : ""}` }, [
      icon("film", 20), el("i", { class: "clip__no", text: String(i + 1) }),
    ]);
    if (clip.thumb) thumb.style.backgroundImage = `url(${clip.thumb})`;
    const meta = [isFinite(clip.duration) ? fmtDuration(clip.duration) : "", fmtSize(clip.file.size)].filter(Boolean).join(" · ");
    return el("div", { class: "clip" }, [
      thumb,
      el("span", { class: "clip__text" }, [
        el("b", { text: clip.file.name || tr("edit.untitled") }),
        el("span", { class: "muted" }, [meta, el("i", { class: "clip__up", "data-upload": String(i) })]),
      ]),
      el("button", {
        class: "clip__remove", type: "button", "aria-label": tr("edit.remove"),
        onclick: () => { if (!state.busy) { removeClip(i); haptic(); } },
      }, [icon("close", 18)]),
    ]);
  }));
  $("#clips-add").hidden = n >= maxClips();
  onUploadProgress();
}

// Длительность читаем браузером до загрузки: слишком длинное видео лучше
// отбить сразу, а не после минуты заливки по мобильной сети. Заодно снимаем
// кадр на обложку: имя файла вроде `IMG_4821.mov` не говорит, то ли это видео.
// `alive()` — файл всё ещё выбран; `onMeta(секунды)`, `onThumb(dataURL)`.
function inspectVideo(file, alive, onMeta, onThumb) {
  const url = URL.createObjectURL(file);
  const probe = document.createElement("video");
  probe.preload = "metadata";
  probe.muted = true;
  probe.playsInline = true;
  // Освобождение — один раз и в любом случае. Перемотка может завершиться
  // вообще без события (`seekable` пуст — так бывает у .mkv и .webm без
  // индекса): тогда ни `seeked`, ни `error` не придут, и видео с буфером
  // осталось бы жить до перезагрузки страницы. Сторож снимает это через три
  // секунды — обложки не будет, остальное работает.
  let freed = false;
  const done = () => {
    if (freed) return;
    freed = true;
    clearTimeout(guard);
    probe.removeAttribute("src");
    // Без load() браузер ещё дочитывает отозванный blob и сыплет ошибками в консоль.
    probe.load();
    URL.revokeObjectURL(url);
  };
  const guard = setTimeout(done, 3000);
  probe.onloadedmetadata = () => {
    const d = probe.duration;
    if (!alive()) { done(); return; }
    onMeta(d);
    try { probe.currentTime = Math.min(0.5, (isFinite(d) ? d : 1) / 2); } catch (_) { done(); }
  };
  probe.onseeked = () => {
    try {
      const side = Math.min(probe.videoWidth, probe.videoHeight);
      if (side && alive()) {
        const c = document.createElement("canvas");
        c.width = c.height = 128;
        c.getContext("2d").drawImage(
          probe, (probe.videoWidth - side) / 2, (probe.videoHeight - side) / 2, side, side, 0, 0, 128, 128,
        );
        onThumb(c.toDataURL("image/jpeg", 0.72));
      }
    } catch (_) { /* кодек не отдаёт кадр в canvas — остаётся иконка */ }
    done();
  };
  probe.onerror = done;
  probe.src = url;
}

function setFile(file, which = "bottom") {
  const slot = SLOTS[which];
  state[slot.key] = file;
  // Нижнее поле и первый кусок ролика — один и тот же файл: выбор в поле
  // заводит список заново, а сброс поля его очищает.
  if (which === "bottom") {
    if (!file) state.clips = [];
    else if (!state.clips.length || state.clips[0].file !== file) state.clips = [{ file, duration: NaN, thumb: "" }];
  }
  const zone = $(slot.zone);
  const thumb = $(slot.thumb);
  zone.classList.toggle("has-file", !!file);
  thumb.style.backgroundImage = "";
  thumb.classList.remove("has-image");
  renderNext();
  renderClips();
  syncUploads();
  if (!file) {
    $(slot.input).value = "";
    renderCta();
    return;
  }
  $(slot.title).textContent = file.name || tr("edit.untitled");
  $(slot.sub).textContent = fmtSize(file.size);
  inspectVideo(file, () => state[slot.key] === file, (d) => {
    $(slot.sub).textContent = `${fmtSize(file.size)} · ${fmtDuration(d)}`;
    // Пределы длины — у речи. Верхнему они не нужны: короткое просто раньше
    // раскроет нижнее на весь экран, длинное обрежется.
    if (which !== "bottom") return;
    const clip = clipOf(file);
    if (clip) clip.duration = d;
    renderClips();
    warnTotalLength();
  }, (dataUrl) => {
    thumb.style.backgroundImage = `url(${dataUrl})`;
    thumb.classList.add("has-image");
    const clip = which === "bottom" ? clipOf(file) : null;
    if (clip) { clip.thumb = dataUrl; renderClips(); }
  });
  renderCta();
}

function renderNext() {
  const btn = $("#next");
  btn.classList.toggle("is-idle", !ready());
  $("#next-sub").textContent = tr(
    ready() ? "edit.next_ready" : (state.layout === "split" && (state.file || state.topFile) ? "split.need_both" : "edit.next_idle"),
  );
}

function setStep(step) {
  state.step = step;
  for (const s of $$("[data-step]")) s.hidden = Number(s.dataset.step) !== step;
  syncDesignMode();
  window.scrollTo({ top: 0 });
  renderHeader();
  syncBackButton();
  syncPreview();
  if (step === 2) {
    // Ленты меряются только видимыми: на скрытом шаге ширина нулевая. А шрифты
    // плиток браузер начинает тянуть, только когда шаг стал видимым, — первый
    // замер идёт по подставному шрифту, поэтому второй ждёт их загрузки.
    //
    // Ленты ставятся к выбранному ОДИН раз, сейчас. Когда шрифты приедут,
    // стрелки и превью пересчитываются, а ленты не трогаются: человек к этому
    // времени уже листает и нажимает, и лента, уехавшая к выбранному стилю,
    // уводит плитку из-под пальца. Ширину плиток, которая меняется с каждым
    // приехавшим шрифтом, держит якорь ленты (`holdAnchor`).
    const refit = () => {
      syncAllArrows();
      preview.render();
    };
    for (const id of ["#preset-tabs", "#accent-chips"]) scrollToActive($(id));
    refit();
    if (document.fonts && document.fonts.ready) requestAnimationFrame(() => document.fonts.ready.then(refit));
  }
}

// Шаг оформления на телефоне занимает ровно окно: превью сверху, под ним
// вкладки, и листается только открытая вкладка. Класс на <html>, потому что
// подстраивать надо и отступ под нижней панелью у .main.
function syncDesignMode() {
  document.documentElement.classList.toggle("is-design", state.screen === "edit" && state.step === 2);
}

// Высота нижней панели нужна вёрстке шага оформления: окно минус шапка минус
// панель. Меряем, а не угадываем: у неё отступ под «чёлку», а с 720 px она
// скрыта вовсе.
function syncTabbarHeight() {
  const bar = $(".tabbar");
  if (!bar) return;
  const put = () => document.documentElement.style.setProperty("--tabbar-h", `${bar.offsetHeight}px`);
  put();
  if (window.ResizeObserver) new ResizeObserver(put).observe(bar);
  addEventListener("resize", put, { passive: true });
  syncViewHeight();
}

// Высота окна для шага оформления — меряем сами. «Стабильная» высота Telegram
// на Android застревала на половине экрана (приложение открылось шторкой, потом
// развернулось), и шаг ужимался: настройки — полоска в палец, ниже пустота.
// Пока открыта клавиатура (фокус в поле), высоту не трогаем: иначе шаг
// сжимался бы под неё и прыгал.
function syncViewHeight() {
  const root = document.documentElement;
  const put = () => {
    const a = document.activeElement;
    if (a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA") && root.style.getPropertyValue("--view-h")) return;
    const h = Math.round(window.innerHeight);
    if (h > 200) root.style.setProperty("--view-h", `${h}px`);
  };
  put();
  addEventListener("resize", put, { passive: true });
  addEventListener("focusout", () => setTimeout(put, 350));
  if (tg && tg.onEvent) try { tg.onEvent("viewportChanged", put); } catch (_) { /* старый клиент */ }
}

function initEdit() {
  $("#preview-play").addEventListener("click", () => { preview.toggle(); haptic(); });
  $("#requirements").addEventListener("click", () => {
    const l = state.boot.limits;
    popup(tr("req.title"), [
      tr("req.duration", { min: l.min_seconds, max: l.max_minutes }),
      tr("req.size", { mb: l.max_upload_mb }),
      l.long_video_seconds && l.max_minutes * 60 > l.long_video_seconds
        ? tr("req.long_video", { min: l.long_video_seconds / 60, mb: l.long_video_max_mb }) : "",
      tr("req.speaker"),
      tr("req.orientation"),
      maxClips() > 1 ? tr("req.clips", { n: maxClips() }) : "",
    ].filter(Boolean).join("\n"));
  });
  $("#via-chat").addEventListener("click", sendViaChat);
  $("#send-in-chat").addEventListener("click", () => {
    haptic();
    openTelegram(`https://t.me/${state.boot.bot_username}`);
  });

  for (const [which, slot] of Object.entries(SLOTS)) {
    const input = $(slot.input);
    input.addEventListener("change", () => {
      const files = Array.from(input.files || []);
      if (which !== "bottom") { setFile(files[0] || null, which); return; }
      // Нижнее поле принимает несколько видео разом и добавляет к уже
      // выбранным. Отмена выбора ничего не сбрасывает: убирают видео крестиком.
      // Значение чистим, чтобы тот же файл можно было выбрать снова.
      if (files.length && !state.busy) addClips(files);
      input.value = "";
    });
    const zone = $(slot.zone);
    zone.addEventListener("click", (ev) => {
      if (state[slot.key] && ev.target.closest(slot.remove)) {
        ev.preventDefault();
        if (!state.busy) { setFile(null, which); haptic(); }
      } else if (state.busy) {
        ev.preventDefault();
      }
    });
    zone.addEventListener("dragover", (ev) => { ev.preventDefault(); zone.classList.add("is-over"); });
    zone.addEventListener("dragleave", () => zone.classList.remove("is-over"));
    zone.addEventListener("drop", (ev) => {
      ev.preventDefault();
      zone.classList.remove("is-over");
      const dropped = Array.from(ev.dataTransfer.files || []);
      if (!dropped.length || state.busy) return;
      if (which === "bottom") addClips(dropped);
      else setFile(dropped[0], which);
    });
  }

  // «Добавить ещё видео»: тот же выбор файлов, что у поля, плюс перетаскивание.
  const add = $("#clips-add");
  add.addEventListener("click", () => { if (!state.busy) { haptic(); $("#file-input").click(); } });
  add.addEventListener("dragover", (ev) => { ev.preventDefault(); add.classList.add("is-over"); });
  add.addEventListener("dragleave", () => add.classList.remove("is-over"));
  add.addEventListener("drop", (ev) => {
    ev.preventDefault();
    add.classList.remove("is-over");
    const dropped = Array.from(ev.dataTransfer.files || []);
    if (dropped.length && !state.busy) addClips(dropped);
  });

  for (const box of $$("[data-option]")) {
    box.addEventListener("change", () => { state.options[box.dataset.option] = box.checked; haptic(); });
  }
  $("#wish-go").addEventListener("click", applyWish);
  // Описание стёрли — пожелание режиссёру уходит вместе с ним: иначе оно
  // молча поехало бы в ролик, хотя на экране его уже нет.
  $("#wish-text").addEventListener("input", () => {
    if ($("#wish-text").value.trim()) return;
    state.options.wish = "";
    wish.got = null;
    renderWish();
  });
  for (const btn of $$("[data-help]")) {
    btn.addEventListener("click", () => popup(...tr(`help.${btn.dataset.help}`)));
  }
  $("#next").addEventListener("click", () => {
    if (!ready()) { haptic("warning"); missingInput().click(); return; }
    haptic();
    setStep(2);
  });
  $("#to-step1").addEventListener("click", () => { haptic(); setStep(1); });
  $("#cta").addEventListener("click", onCta);
  initMusic();
}

// ------------------------------------------------------------------ фоновая музыка

function mmss(seconds) {
  const s = Math.round(seconds || 0);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function normalizedMusicVolume(value) {
  return Number.isFinite(value) ? Math.max(0, Math.min(100, Math.round(value))) : 20;
}

function initialMusicMode() {
  return state.music.own ? "own" : state.options.music ? "auto" : "off";
}

function initialMusicOptions() {
  return { ...state.options, music: initialMusicMode() === "auto", music_volume: normalizedMusicVolume(state.options.music_volume), accent: state.accent };
}

function musicReadyToStart() {
  return initialMusicMode() !== "own" || (state.music.status === "ready" && !!state.music.id);
}

function isDirectAudioUrl(raw) {
  try {
    const u = new URL(raw);
    return u.protocol === "https:" && !!u.hostname && !u.username && !u.password;
  } catch (_) { return false; }
}

function renderMusic() {
  const m = state.music;
  if (m.own) state.options.music = false;
  const card = $("#music-card");
  if (!card) return;
  const mode = initialMusicMode();
  const locked = state.busy;
  const input = $("#music-input");
  const autoAvailable = !state.boot?.switches || state.boot.switches.includes("music");
  const ownAvailable = state.boot?.music_upload !== false;
  for (const button of $$("[data-music-mode]")) {
    const active = button.dataset.musicMode === mode;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-pressed", String(active));
    button.disabled = locked || (button.dataset.musicMode === "auto" && !autoAvailable)
      || (button.dataset.musicMode === "own" && !ownAvailable);
  }
  card.dataset.state = m.status;
  $("#music-own-fields").hidden = mode !== "own";
  $("#music-volume-box").hidden = mode === "off";
  const volume = normalizedMusicVolume(state.options.music_volume);
  $("#music-volume").value = String(volume);
  $("#music-volume-value").textContent = `${volume}%`;
  $("#music-volume").disabled = locked;
  $("#music-file-pick").disabled = locked;
  $("#music-clear").hidden = m.status === "empty" && !input.value;
  $("#music-clear").disabled = locked;
  input.disabled = locked;
  $("#music-paste").disabled = locked;
  $("#music-rights").disabled = locked;
  $("#music-check").disabled = locked || !$("#music-rights").checked || !isDirectAudioUrl(input.value.trim()) || m.status === "checking";
  $("#music-status-text").textContent = {
    empty: tr("music.hint"),
    checking: tr("music.checking"),
    ready: m.duration == null ? tr("music.custom_ready") : tr("music.ready", { t: mmss(m.duration) }),
    error: m.error || "",
  }[m.status];
  const player = $("#music-preview");
  player.hidden = mode !== "own" || m.status !== "ready" || !m.preview;
  if (player.hidden) {
    player.pause();
    if (player.hasAttribute("src")) { player.removeAttribute("src"); player.load(); }
  } else if (player.getAttribute("src") !== m.preview) player.src = m.preview;
  try { player.volume = volume / 100; } catch (_) { /* iOS limits media playback volume */ }
  if (state.boot) renderCta();
}

function clearMusic({ preserveMode = false } = {}) {
  const own = preserveMode && state.music.own;
  state.music = { own, status: "empty", id: null, duration: null, error: null, seq: state.music.seq + 1, url: "", preview: null };
  $("#music-input").value = "";
  $("#music-file").value = "";
  $("#music-rights").checked = false;
  renderMusic();
}

function chooseMusic(mode) {
  if (state.busy || (mode === "own" && state.boot?.music_upload === false)) return;
  if (mode !== initialMusicMode()) {
    state.options.music = mode === "auto";
    // Switching away from custom invalidates pending responses as well.
    if (mode !== "own") clearMusic();
    else state.music.own = true;
  }
  renderMusic();
  haptic();
}

async function loadOwnMusic(path, request, source = "") {
  if (state.busy || initialMusicMode() !== "own") return;
  const seq = state.music.seq + 1;
  state.music = { own: true, status: "checking", id: null, duration: null, error: null, seq, url: source, preview: null };
  renderMusic();
  try {
    const res = await api(path, request);
    if (state.music.seq !== seq) return;
    if (!res.music_id) throw new Error(tr("music.need_track"));
    state.music = { ...state.music, status: "ready", id: res.music_id, duration: res.duration, preview: res.url || null };
    haptic("success");
  } catch (e) {
    if (state.music.seq !== seq) return;
    state.music = { ...state.music, status: "error", error: e.message };
    haptic("error");
  }
  renderMusic();
}

async function checkMusic(raw) {
  const url = (raw || "").trim();
  if (!$("#music-rights").checked) { popup(tr("err.title"), tr("music.need_rights")); return; }
  if (!isDirectAudioUrl(url)) { popup(tr("err.title"), tr("music.need_https")); return; }
  await loadOwnMusic("/api/music", { method: "POST", body: { url, rights_confirmed: true } }, url);
}

function initMusic() {
  const input = $("#music-input");
  for (const button of $$("[data-music-mode]")) button.addEventListener("click", () => chooseMusic(button.dataset.musicMode));
  $("#music-volume").addEventListener("input", (ev) => {
    state.options.music_volume = normalizedMusicVolume(Number(ev.target.value));
    $("#music-volume-value").textContent = `${state.options.music_volume}%`;
    try { $("#music-preview").volume = state.options.music_volume / 100; } catch (_) {}
  });
  input.addEventListener("input", () => {
    // A changed link cannot reuse the previous confirmation or music id.
    const seq = state.music.seq + 1;
    state.music = { own: true, status: "empty", id: null, duration: null, error: null, seq, url: "", preview: null };
    $("#music-rights").checked = false;
    renderMusic();
  });
  $("#music-rights").addEventListener("change", () => {
    if (!$("#music-rights").checked && state.music.url) {
      state.music = { ...state.music, seq: state.music.seq + 1, status: "empty", id: null, url: "", preview: null };
    }
    renderMusic();
  });
  input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); input.blur(); } });
  $("#music-paste").addEventListener("click", async () => {
    haptic();
    try {
      const text = await navigator.clipboard.readText();
      if (text) { input.value = text.trim(); input.dispatchEvent(new Event("input")); return; }
    } catch (_) { /* Telegram WebView often restricts the clipboard */ }
    input.focus();
  });
  $("#music-check").addEventListener("click", () => checkMusic(input.value));
  $("#music-file-pick").addEventListener("click", () => { if (!state.busy) $("#music-file").click(); });
  $("#music-file").addEventListener("change", () => {
    const file = $("#music-file").files?.[0];
    $("#music-file").value = "";
    if (!file) return;
    input.value = "";
    $("#music-rights").checked = false;
    void loadOwnMusic("/api/music-upload", { method: "POST", body: file, raw: true });
  });
  $("#music-clear").addEventListener("click", () => { haptic(); clearMusic({ preserveMode: true }); });
  renderMusic();
}

// Платит ли пользователь за ролик. Владельцы не платят никогда, остальные —
// пока не включён бесплатный режим (`free` в bootstrap, FREE_VIDEOS на сервере).
function pays(u) {
  return !u.is_admin && !(state.boot && state.boot.free);
}

function renderCta(progressText, share) {
  const btn = $("#cta");
  const u = state.boot && state.boot.user;
  const title = $("#cta-title");
  const sub = $("#cta-sub");
  $("#cta-fill").style.width = share ? `${Math.round(share * 100)}%` : "0";
  if (!u) return;
  // Пока идёт загрузка или проверка, кнопку ведёт только она: опрос баланса
  // (loadJobs → renderBalance) сбрасывал «Загрузка N%» в обычный вид.
  if (!progressText && state.busy) return;
  $("#via-chat").hidden = Boolean(progressText) || !chatTakes();
  if (progressText) {
    title.textContent = progressText;
    sub.textContent = tr("cta.keep_open");
    btn.disabled = true;
    return;
  }
  btn.disabled = false;
  if (pays(u) && u.balance < videoCost()) {
    title.textContent = tr("cta.topup");
    sub.textContent = tr("cta.missing", { n: tokensText(videoCost() - u.balance) });
  } else {
    // Пока файла нет, нажатие открывает выбор файла, а не запускает монтаж —
    // так кнопка и должна называться.
    title.textContent = tr(ready() ? "cta.edit" : "cta.choose");
    // Владельцу — что монтаж ему ничего не стоит; остальным в бесплатном режиме —
    // нейтральная подсказка, без «бесплатно»: продукт выглядит готовым к продаже.
    const free = u.is_admin ? "cta.free" : "cta.ready";
    sub.textContent = !ready()
      ? tr(state.layout === "split" ? "split.need_both" : "cta.pick")
      : (pays(u) ? tr("cta.charge", { c: tokensText(videoCost()), n: u.balance }) : tr(free));
    // Видео ещё едет на сервер в фоне — пусть это будет видно и здесь.
    const jobs = ready() ? wantedFiles().map((f) => uploads.get(f)).filter(Boolean) : [];
    const share = jobs.length ? uploadShare() : 1;
    if (jobs.some((j) => j.error)) sub.textContent = `${tr("up.retry")} · ${sub.textContent}`;
    else if (share < 1) sub.textContent = `${tr("up.progress", { p: Math.floor(share * 100) })} · ${sub.textContent}`;
    if (ready() && !musicReadyToStart()) {
      sub.textContent = tr(state.music.status === "checking" ? "music.pending" : "music.need_track");
    }
  }
}

async function onCta() {
  if (state.busy) return;
  const u = state.boot.user;
  if (pays(u) && u.balance < videoCost()) { go("tariffs"); return; }
  if (!ready()) { haptic("warning"); missingInput().click(); return; }
  if (!musicReadyToStart()) {
    haptic("warning");
    popup(tr("err.title"), tr(state.music.status === "checking" ? "music.pending" : "music.need_track"));
    return;
  }
  state.busy = true;
  renderMusic();
  guardClosing(true);
  try {
    const res = await uploadAndStart();
    const job = res.job;
    haptic("success");
    state.stashedClips = [];
    setFile(null);
    setFile(null, "top");
    clearMusic();
    state.step = 1;
    for (const s of $$("[data-step]")) s.hidden = Number(s.dataset.step) !== 1;
    state.jobs = [job, ...state.jobs.filter((j) => j.id !== job.id)];
    state.jobsLoaded = true;
    renderActivity();
    void loadJobs();
    const accepted = tr("toast.queued");
    toast(res.music_dropped ? accepted + " " + tr("music.dropped") : accepted);
  } catch (e) {
    haptic("error");
    if (e.status === 402) { await refreshBoot(); go("tariffs"); }
    popup(tr("err.title"), e.message || tr("upload.lost"));
    // Сервер стёр принятые файлы. Файл с изъяном (не видео, не та длина) —
    // ждём, пока его заменят; в остальном (баланс, сеть, очередь) заливаем
    // заново в фоне, чтобы следующее нажатие не ждало всей загрузки.
    if (![400, 413, 415, 422].includes(e.status)) syncUploads();
  } finally {
    state.busy = false;
    guardClosing(false);
    renderMusic();
    renderCta();
  }
}

// «Через чат»: выбранное на шаге оформления запоминается на сервере, а видео
// человек присылает боту. Чат Telegram заливает сам и свёрнутым — WebView на
// iOS при сворачивании замирает, и загрузка из приложения встаёт.
// Через чат уходит одно видео и не больше лимита облачного Bot API: файл
// крупнее бот из чата не получит, и человек зря прождал бы загрузку в Telegram.
function chatTakes() {
  if (state.layout === "split" || state.clips.length > 1 || initialMusicMode() === "own") return false;
  const mb = state.boot && state.boot.limits && state.boot.limits.chat_mb;
  return !mb || !state.file || state.file.size <= mb * 1024 * 1024;
}

async function sendViaChat() {
  if (state.busy || initialMusicMode() === "own") return;
  haptic();
  const btn = $("#via-chat");
  btn.disabled = true;
  try {
    await api("/api/settings", { method: "POST", body: { preset: state.preset, options: { ...state.options, accent: state.accent } } });
  } catch (e) {
    // Старый сервер без этой ручки: ролик из чата возьмёт прошлые настройки — в чат всё равно ведём.
    if (e.status !== 404) { btn.disabled = false; popup(tr("err.title"), e.message); return; }
  }
  btn.disabled = false;
  popup(tr("chat.title"), tr("chat.text"));
  openTelegram(`https://t.me/${state.boot.bot_username}`);
}

// Один файл кусками; `onBytes(сколько принято)` — для общей полосы прогресса.
// Ждать, пока страница снова станет видимой (приложение развернули).
function untilVisible() {
  return new Promise((done) => {
    if (!document.hidden) { done(); return; }
    const back = () => {
      if (document.hidden) return;
      document.removeEventListener("visibilitychange", back);
      done();
    };
    document.addEventListener("visibilitychange", back);
  });
}

// Пока видео уходит на сервер, случайное закрытие приложения стоит всей
// загрузки: Telegram переспросит. После загрузки закрывать можно свободно.
function guardClosing(on) {
  if (!tg) return;
  try {
    if (on) tg.enableClosingConfirmation && tg.enableClosingConfirmation();
    else tg.disableClosingConfirmation && tg.disableClosingConfirmation();
  } catch (_) { /* старый клиент */ }
}

// Кусок — через XHR, а не fetch: у fetch нет прогресса отправки, и полоса
// стояла на «0%», пока не уйдут целые 8 МБ (на мобильной сети — десятки секунд).
function putChunk(path, blob, onSent, job) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    if (job) {
      // Кусков в полёте несколько — отмена обязана оборвать каждый.
      job.xhrs = job.xhrs || new Set();
      job.xhrs.add(x);
      x.onloadend = () => job.xhrs.delete(x);
    }
    x.open("PUT", path);
    x.setRequestHeader("Authorization", `tma ${tg ? tg.initData : ""}`);
    x.upload.onprogress = (ev) => onSent(ev.loaded);
    x.onload = () => {
      let data = {};
      try { data = JSON.parse(x.responseText || "{}"); } catch (_) { /* пустой ответ */ }
      if (x.status >= 200 && x.status < 300) { resolve(data); return; }
      const err = new Error(data.error || `HTTP ${x.status}`);
      err.status = x.status;
      err.data = data;
      reject(err);
    };
    x.onerror = x.ontimeout = x.onabort = () => reject(new Error(tr("upload.lost")));
    x.send(blob);
  });
}

// Продолжает прерванное: у задания остаются номер приёма и принятые байты,
// и повтор после обрыва идёт с того же места, а не новым приёмом с нуля.
async function uploadOne(file, onBytes, job = {}) {
  const size = file.size;
  let failures = 0;
  // Сбой сети (у ошибки нет статуса) и 5xx — повторяем; 4xx — отказ по делу.
  const retry = async (e) => {
    if (job.cancelled) throw CANCELLED;
    if (e.status && e.status < 500) throw e;
    // Приложение свёрнуто («⌄» в Telegram) — страница жива и грузит дальше, а
    // если ушли из Telegram совсем, телефон может придержать сеть. Ни то, ни
    // другое не повод сдаваться: пробуем снова, не считая попыток, а при
    // возвращении — сразу.
    if (document.hidden) {
      await Promise.race([untilVisible(), new Promise((r) => setTimeout(r, 5000))]);
      failures = 0;
      return;
    }
    failures += 1;
    if (failures > 8) throw new Error(tr("upload.lost"));
    await new Promise((r) => setTimeout(r, Math.min(8000, 1500 * failures)));
  };
  for (;;) {
    if (job.cancelled) throw CANCELLED;
    if (!job.id) {
      try {
        // Отпечаток: тот же файл, присланный раньше, сервер возьмёт у себя.
        if (job.fingerprint === undefined) job.fingerprint = await fileFingerprint(file);
        const start = await api("/api/uploads", { method: "POST", body: { size, name: file.name, fingerprint: job.fingerprint } });
        job.id = start.upload_id;
        job.chunk = start.chunk_bytes;
        job.received = start.received || 0;
        failures = 0;
      } catch (e) { await retry(e); continue; }
    }
    if (job.received >= size) return job.id;
    // Куски идут в несколько потоков: через туннель один поток даёт 0.65 МБ/с,
    // четыре — втрое-вчетверо больше (замер 06.12.2026). Кусок, пришедший
    // раньше очереди, сервер придерживает (`ahead=1`) и дописывает встык;
    // `received` в ответе — всегда «принято подряд», с него и идёт докачка.
    const base = job.received;
    const flying = new Map(); // смещение → отправлено байт
    let next = base;
    let landed = 0; // байты кусков этого захода, принятых сервером
    let halted = false; // заход сорван: его потоки новых кусков не берут
    const report = () => {
      let n = base + landed;
      for (const sent of flying.values()) n += sent;
      onBytes(Math.min(size, n));
    };
    report();
    const stream = async () => {
      for (;;) {
        if (job.cancelled || halted || next >= size) return;
        const at = next;
        const blob = file.slice(at, Math.min(size, at + job.chunk));
        next = at + blob.size;
        flying.set(at, 0);
        try {
          const res = await putChunk(`/api/uploads/${job.id}?offset=${at}&ahead=1`, blob, (n) => { flying.set(at, n); report(); }, job);
          job.received = Math.max(job.received, res.received || 0);
          landed += blob.size;
        } finally {
          flying.delete(at);
        }
        failures = 0;
        report();
      }
    };
    try {
      const streams = [];
      for (let i = 0; i < UPLOAD_STREAMS; i += 1) streams.push(stream());
      // Первый сбой обрывает остальные потоки: дальше решает одно место ниже.
      await Promise.all(streams.map((p) => p.catch((e) => { halted = true; abortChunks(job); throw e; })));
      // Все куски ушли, а подряд принято меньше (сервер потерял придержанный
      // кусок) — следующий круг дошлёт с его числа.
      if (job.received < size && failures++ > 8) throw new Error(tr("upload.lost"));
    } catch (e) {
      halted = true;
      abortChunks(job);
      if (job.cancelled) throw CANCELLED;
      // 409 — сервер принял больше или меньше, чем мы думаем: продолжаем с его числа.
      if (e.status === 409 && e.data && typeof e.data.received === "number") { job.received = e.data.received; continue; }
      // Приём истёк или вытеснен новым — заводим новый.
      if (e.status === 404) { job.id = null; job.received = 0; continue; }
      await retry(e);
    }
  }
}

// Отпечаток файла — размер и три окна по мегабайту (начало, середина, конец):
// тот же счёт ведёт сервер (`file_fingerprint`). Не хеш целиком: телефон читал
// бы гигабайт в память. Нечем считать (старый WebView) — файл грузится как обычно.
const FINGERPRINT_WINDOW = 1024 * 1024;

async function fileFingerprint(file) {
  try {
    const size = file.size;
    const w = FINGERPRINT_WINDOW;
    const parts = [new TextEncoder().encode(`${size}:`)];
    const windows = size <= 3 * w ? [[0, size]] : [0, Math.floor(size / 2), size - w].map((at) => [at, at + w]);
    for (const [from, to] of windows) parts.push(new Uint8Array(await file.slice(from, to).arrayBuffer()));
    const all = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let at = 0;
    for (const p of parts) { all.set(p, at); at += p.length; }
    const digest = await crypto.subtle.digest("SHA-256", all);
    return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
  } catch (_) {
    return null;
  }
}

// Сколько кусков одного файла едет разом. Четыре: по замеру каждый поток
// добавляет скорость почти целиком, а шесть — предел соединений браузера на
// один адрес, и запросам самого приложения нужно оставить место.
const UPLOAD_STREAMS = 4;

function abortChunks(job) {
  for (const x of [...(job.xhrs || [])]) {
    try { x.abort(); } catch (_) { /* уже завершён */ }
  }
}

// Когда сеть вернётся (или через полминуты, если браузер не знает о сети), — ещё раз.
function whenOnline(fn) {
  if (navigator.onLine === false) addEventListener("online", () => setTimeout(fn, 800), { once: true });
  else setTimeout(fn, 30000);
}

// ---- Фоновая загрузка. Видео начинает уходить на сервер, как только его
// выбрали: пока человек выбирает стиль и цвет, байты уже едут, и к «Смонтировать»
// ждать почти нечего (так делает и Brandly). Деньги списывает только `finish`,
// так что ранняя загрузка ничего не стоит. Файлы идут по одному — первый
// догружается раньше, чем если бы все делили канал.
const CANCELLED = new Error("cancelled");
const uploads = new Map(); // File → { sent, done, error, id, promise, xhr, cancelled }
let uploadChain = Promise.resolve();
const tooBigWarned = new WeakSet();

// Какие файлы нужны ролику сейчас: нижнее и верхнее в «Двух видео», иначе все куски.
function wantedFiles() {
  return (state.layout === "split" ? [state.file, state.topFile] : state.clips.map((c) => c.file)).filter(Boolean);
}

function startUpload(file, job = { sent: 0, done: false, error: null, id: null, received: 0, xhr: null, cancelled: false }) {
  uploads.set(file, job);
  job.error = null;
  job.promise = uploadChain = uploadChain.then(async () => {
    if (job.cancelled) return;
    try {
      await uploadOne(file, (n) => { job.sent = n; onUploadProgress(); }, job);
      job.sent = file.size;
      job.done = true;
    } catch (e) {
      if (e === CANCELLED) return;
      job.error = e;
      // Сорвалась по сети — пробуем сами, когда сеть вернётся, с того же байта.
      if (!e.status || e.status >= 500) whenOnline(() => { if (uploads.get(file) === job && job.error) startUpload(file, job); });
    }
    onUploadProgress();
  });
  guardClosing(true);
}

// Файл убрали из ролика: загрузка останавливается, а принятое сервер стирает
// сразу — иначе брошенные заявки съедали бы квоту открытых загрузок.
function cancelUpload(file) {
  const job = uploads.get(file);
  if (!job) return;
  uploads.delete(file);
  job.cancelled = true;
  abortChunks(job);
  job.promise.then(() => {
    if (job.id) api(`/api/uploads/${job.id}`, { method: "DELETE" }).catch(() => { /* уберёт уборщик */ });
  });
}

// Привести загрузки к выбранным файлам. Зовётся после каждого изменения выбора.
function syncUploads() {
  const want = new Set(wantedFiles());
  // Выбранное, но сейчас не нужное (верхнее видео в «Одном видео», куски,
  // отложенные на время «Двух видео») не отменяем: вернутся — не грузить заново.
  const keep = new Set([...want, state.topFile, ...(state.stashedClips || []).map((c) => c.file)]);
  for (const file of [...uploads.keys()]) if (!keep.has(file)) cancelUpload(file);
  const mb = (state.boot && state.boot.limits.max_upload_mb) || Infinity;
  for (const file of want) {
    if (uploads.has(file)) continue;
    // Больше предела сервер не примет — сказать сразу, а не после «Смонтировать».
    if (file.size > mb * 1024 * 1024) {
      if (!tooBigWarned.has(file)) { tooBigWarned.add(file); toast(tr("file.too_big", { mb })); }
      continue;
    }
    startUpload(file);
  }
  onUploadProgress();
}

// После `finish` (удачного или нет) сервер свои приёмы уже забрал или стёр.
function forgetUploads() {
  for (const job of uploads.values()) job.cancelled = true;
  uploads.clear();
}

function uploadShare(files = wantedFiles()) {
  const total = files.reduce((n, f) => n + f.size, 0);
  if (!total) return 1;
  const sent = files.reduce((n, f) => {
    const job = uploads.get(f);
    return n + (!job ? 0 : job.done ? f.size : job.sent);
  }, 0);
  return sent / total;
}

let progressFrame = 0;
function onUploadProgress() {
  if (progressFrame) return;
  progressFrame = requestAnimationFrame(() => {
    progressFrame = 0;
    const busy = [...uploads.values()].some((j) => !j.done && !j.error);
    if (!busy && !state.busy) guardClosing(false);
    for (const row of $$("[data-upload]")) {
      const clip = state.clips[Number(row.dataset.upload)];
      const job = clip && uploads.get(clip.file);
      row.textContent = !job ? "" : job.done ? tr("up.done") : job.error ? tr("up.retry")
        : tr("up.progress", { p: Math.floor((job.sent / clip.file.size) * 100) });
      row.classList.toggle("is-done", !!(job && job.done));
    }
    if (state.uploadView) state.uploadView();
    else if (!state.busy) renderCta();
  });
}

// Дождаться всех нужных файлов. Сорвавшуюся фоновую загрузку пробуем ещё раз:
// между выбором и нажатием могла пропасть сеть.
async function awaitUploads(files) {
  const ids = [];
  for (const f of files) {
    let job = uploads.get(f);
    if (!job) { startUpload(f); job = uploads.get(f); }
    else if (job.error) startUpload(f, job); // тот же приём, с принятого байта
    await job.promise;
    if (job.error) throw job.error;
    ids.push(job.id);
  }
  return ids;
}

// Нижнее видео, затем верхнее («Два видео»), и одна задача на оба. Полоса —
// общая по байтам: два прогресса подряд читались бы как «загрузилось и
// началось заново».
async function uploadAndStart() {
  const split = state.layout === "split";
  const files = wantedFiles();
  state.uploadView = () => {
    const share = uploadShare(files);
    renderCta(tr("cta.uploading", { p: Math.floor(share * 100) }), share);
  };
  state.uploadView();
  let ids;
  try {
    ids = await awaitUploads(files);
  } finally {
    state.uploadView = null;
  }
  renderCta(tr("cta.checking"), 1);
  const body = {
    preset: state.preset,
    // Шрифта в опциях нет: его задаёт стиль (отдельный выбор убран).
    options: initialMusicOptions(),
  };
  // Второй файл — верх «Двух видео», а в обычном режиме остальные файлы —
  // продолжение ролика: сервер склеит их по порядку в один исходник.
  if (split) { if (ids[1]) body.top_upload_id = ids[1]; }
  else if (ids.length > 1) body.extra_upload_ids = ids.slice(1);
  // Своя музыка — только подтверждённый id; авто и без музыки не передают файл.
  if (initialMusicMode() === "own") body.music_id = state.music.id;
  try {
    const made = await api(`/api/uploads/${ids[0]}/finish`, { method: "POST", body });
    // Описание писали под этот ролик: следующий начинается с чистого поля.
    state.options.wish = "";
    wish.got = null;
    $("#wish-text").value = "";
    renderWish();
    return made;
  } finally {
    // Удачный `finish` забрал приёмы себе, неудачный их стёр (или они
    // недогружены — 409): в любом случае следующее нажатие заливает заново.
    forgetUploads();
  }
}

// ------------------------------------------------------------------ «Главная»

function jobTitle(j) {
  if (j && j.kind === "cover") return tr("cover.title");
  const title = tr("jobs.reel");
  // Версия из редактора сцен называет себя: «Монтаж · версия 3».
  return j && j.version > 1 ? tr("jobs.version", { t: title, n: j.version }) : title;
}

const isActive = (j) => j.status === "queued" || j.status === "running";

function fmtClock(iso) {
  return iso ? new Date(iso).toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" }) : "";
}
function fmtDay(iso) {
  return iso ? new Date(iso).toLocaleDateString(locale(), { day: "numeric", month: "long" }) : "";
}

// Вторая строка ролика: «00:38 · хранится до 24 дек.».
function jobSub(j) {
  if (isActive(j)) return `${tr(`status.${j.status}`)} · ${Math.round((j.progress || 0) * 100)}%`;
  const parts = [fmtClock(j.created_at)];
  if (j.status !== "done") parts.push(tr(`status.${j.status}`));
  else if (j.purged) parts.push(tr("jobs.purged_short"));
  else {
    if (j.watermarked) parts.push(tr("trial.badge"));
    if (j.expires_at) parts.push(tr("jobs.keep", { d: fmtDate(j.expires_at) }));
  }
  return parts.filter(Boolean).join(" · ");
}

// Адрес миниатюры подписан сроком и в каждом ответе сервера новый, а кадр тот
// же. Держим первый адрес: иначе браузер тянул бы картинку заново на каждую
// перерисовку списка, и строки мигали бы.
const thumbUrls = new Map();
function thumbOf(j) {
  if (!j.thumb_url) return "";
  if (!thumbUrls.has(j.id)) thumbUrls.set(j.id, j.thumb_url);
  return thumbUrls.get(j.id);
}

function jobThumb(j) {
  const box = el("span", { class: "thumb" }, [icon(isActive(j) ? "clock" : "film", 20)]);
  const url = thumbOf(j);
  if (url) {
    const img = el("img", { src: url, alt: "", loading: "lazy", decoding: "async" });
    img.addEventListener("load", () => box.classList.add("has-image"));
    // Подпись истекла или кадр не снялся — остаётся значок, а адрес спросим заново.
    img.addEventListener("error", () => { img.remove(); thumbUrls.delete(j.id); });
    box.append(img);
  }
  return box;
}

const isCover = (j) => j.kind === "cover";
const playable = (j) => j.status === "done" && !!(isCover(j) ? j.image_url : j.video_url) && !j.purged;

// Нажатие на ролик: готовый открывается в плеере, остальные ведут в «Результаты».
function openJob(j) {
  if (playable(j)) openPlayer(j);
  else go("videos");
}

async function sendToChat(j, btn) {
  if (btn) btn.disabled = true;
  try {
    await api(`/api/jobs/${j.id}/send`, { method: "POST" });
    haptic("success");
    toast(tr("jobs.sent"));
  } catch (e) {
    haptic("error");
    popup(tr("jobs.not_sent"), e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// «Скачать файл»: мастер в полном качестве, мимо сжатия Telegram (Кирилл
// 13.12.2026: «можем сделать файлом, чтобы качество не терялось?»). Новые
// клиенты Telegram показывают своё окно загрузки (`downloadFile`, Bot API 8.0),
// старые открывают ссылку в браузере.
function downloadJob(j) {
  j = state.jobs.find((item) => item.id === j.id) || j;
  haptic();
  const mediaUrl = isCover(j) ? j.image_url : j.video_url;
  if (!mediaUrl) return;
  const url = new URL(`${mediaUrl}&dl=1`, location.href).href;
  const name = `ClipLy-${String(j.id).slice(0, 8)}${j.watermarked ? "-trial" : ""}.${isCover(j) ? "jpg" : "mp4"}`;
  try {
    if (tg && tg.downloadFile && tg.isVersionAtLeast && tg.isVersionAtLeast("8.0")) {
      tg.downloadFile({ url, file_name: name });
      return;
    }
  } catch (_) { /* старый клиент — ниже ссылкой */ }
  if (tg && tg.openLink) tg.openLink(url);
  else window.open(url, "_blank");
}

// A single honest, dismissible offer, based on the actual package catalogue.
function cheapestTrialPackage() {
  const packs = packageFacts();
  const methods = state.boot.pay_methods || [];
  const usable = packs.flatMap((p) => methods.filter((m) => m.kind === "stars" ? p.stars > 0 :
    p.rub > 0 && p.rub >= (m.min_rub || 0)).map((m) => ({ p, m })));
  // Prefer the user's chosen method, then the cheapest package in each
  // currency. Do not compare different currencies as if they were equivalent.
  const chosen = usable.find(({ m }) => m.key === state.payMethod) || usable[0];
  if (!chosen) return null;
  const same = usable.filter(({ m }) => m.key === chosen.m.key);
  const price = (x) => x.m.kind === "stars" ? x.p.stars : x.p.rub;
  const cheapest = same.reduce((a, b) => price(a) <= price(b) ? a : b);
  return {
    ...cheapest,
    label: cheapest.m.kind === "stars" ? `${cheapest.p.stars} ⭐` : `${fmtRub(cheapest.p.rub)} ₽`,
  };
}

function trialTargetKey() { return `cliply-unlock-target:${state.boot.user.id}`; }

function openTrialUpsell(j) {
  const current = state.jobs.find((item) => item.id === j.id) || j;
  if (!playable(current) || !current.watermarked) { if (playable(current)) openPlayer(current); return; }
  const pkg = cheapestTrialPackage();
  const thumb = thumbOf(current);
  const benefits = ["trial.benefit_quality", "trial.benefit_clean", "trial.benefit_keep"];
  openSheet(tr("trial.ready"), [
    el("div", { class: "trial-offer" }, [
      el("div", { class: "trial-offer__hero" }, [
        thumb ? el("img", { src: thumb, alt: "", class: "trial-offer__thumb" }) :
          el("span", { class: "trial-offer__fallback" }, icon("film", 34)),
        el("div", { class: "trial-offer__hero-text" }, [
          el("span", { class: "trial-offer__badge" }, [icon("spark", 14), el("span", { text: tr("trial.badge") })]),
          el("h2", { text: tr("trial.title") }),
        ]),
      ]),
      el("video", { class: "player trial-offer__player", src: current.video_url, controls: true, playsinline: true, preload: "metadata", poster: thumb || "" }),
      el("p", { class: "muted", text: pkg && pkg.p.starter
        ? tr("trial.starter_terms", { n: pkg.p.tokens }) : tr("trial.subtitle") }),
      el("div", { class: "trial-offer__benefits" }, benefits.map((key) =>
        el("div", {}, [icon("check", 17), el("span", { text: tr(key) })]))),
      el("button", { class: "cta cta--slim trial-offer__cta", type: "button", onclick: () => {
        state.trialTarget = current.id;
        try { localStorage.setItem(trialTargetKey(), current.id); } catch (_) {}
        if (pkg) { state.pkg = pkg.p.tokens; state.payMethod = pkg.m.key; }
        go("tariffs");
      } }, [
        el("span", { class: "cta__title", text: pkg ? tr("trial.pay_now", { price: pkg.label }) : tr("trial.unlock") }),
        pkg ? el("span", { class: "cta__sub", text: pkg.p.starter ? tr("trial.starter") : tr("trial.price", { price: pkg.label }) }) : null,
      ]),
      el("button", { class: "btn-soft trial-offer__secondary", type: "button",
        text: tr("trial.free_download"), onclick: () => downloadJob(current) }),
      el("p", { class: "muted small trial-offer__hint", text: tr("trial.free_hint") }),
    ]),
  ]);
}

function maybeTrialOffer() {
  if (state.busy || !$("#sheet").hidden) return;
  if (state.boot.user.clean_export_unlocked) {
    if (state.trialTarget && state.screen === "videos") {
      const original = state.jobs.find((j) => j.id === state.trialTarget && playable(j) && !j.watermarked);
      if (original) {
        state.trialTarget = null;
        try { localStorage.removeItem(trialTargetKey()); } catch (_) {}
        openPlayer(original);
      }
    }
    return;
  }
  if (!["home", "studio", "videos"].includes(state.screen)) return;
  if (state.trialTarget) {
    const target = state.jobs.find((j) => j.id === state.trialTarget && playable(j));
    if (target) {
      if (target.watermarked && !state.trialPrompted) {
        state.trialPrompted = true;
        openTrialUpsell(target);
      }
      return;
    }
    // A stale target from a purged/missing job cannot hide future offers.
    state.trialTarget = null;
    try { localStorage.removeItem(trialTargetKey()); } catch (_) {}
  }
  const ready = state.jobs.filter((j) => playable(j) && j.watermarked && !isCover(j));
  if (!ready.length || state.trialPrompted) return;
  const key = `cliply-trial-offer-v1:${state.boot.user.id}`;
  try { if (localStorage.getItem(key)) { state.trialPrompted = true; return; } } catch (_) {}
  const first = ready[ready.length - 1];
  state.trialPrompted = true;
  try { localStorage.setItem(key, first.id); } catch (_) {}
  openTrialUpsell(first);
}

function openPlayer(j) {
  j = state.jobs.find((item) => item.id === j.id) || j;
  haptic();
  openSheet(jobTitle(j), [
    isCover(j)
      ? el("img", { class: "player", src: j.image_url, alt: (j.cover && j.cover.text) || tr("cover.title") })
      // `#t=0.1` — пока ролик не запущен, плеер показывает кадр, а не чёрный прямоугольник.
      : el("video", { class: "player", src: `${j.video_url}#t=0.1`, controls: true, playsinline: true, preload: "metadata" }),
    el("p", { class: "muted small player__meta", text: jobSub(j) }),
    j.watermarked ? el("div", { class: "trial-inline", text: tr("trial.pay_hint") }) : null,
    el("div", { class: "player__actions" }, [
      j.watermarked ? el("button", { class: "cta cta--slim", type: "button", onclick: () => openTrialUpsell(j) }, [
        el("span", { class: "cta__title", text: tr("trial.unlock") }),
      ]) : null,
      el("button", { class: j.watermarked ? "btn-soft" : "cta cta--slim", type: "button", onclick: (ev) => sendToChat(j, ev.currentTarget) }, [
        el("span", { class: j.watermarked ? "" : "cta__title", text: tr("jobs.send") }),
      ]),
      j.editable ? el("button", {
        class: "btn-soft", type: "button", text: tr("jobs.edit"), onclick: () => openEditor(j.id),
      }) : null,
      el("button", {
        class: "btn-soft", type: "button", text: tr(isCover(j) ? "jobs.download_cover" : j.watermarked ? "trial.free_download" : "jobs.download"), onclick: () => downloadJob(j),
      }),
    ]),
  ]);
}

function renderHome() {
  const box = $("#home-recent");
  if (!state.jobsLoaded) {
    box.replaceChildren(el("div", { class: "skeleton skeleton--flat" }));
    return;
  }
  const recent = state.jobs.slice(0, 3);
  if (!recent.length) {
    box.replaceChildren(el("button", { class: "list-row", type: "button", onclick: () => go("studio") }, [
      el("span", { class: "thumb" }, [icon("film", 20)]),
      el("span", { class: "list-row__text" }, [el("b", { text: tr("home.empty") }), el("span", { class: "muted", text: tr("home.empty_sub") })]),
      icon("chevron", 18, "chev"),
    ]));
    return;
  }
  box.replaceChildren(...recent.map((j) =>
    el("button", { class: "list-row", type: "button", onclick: () => openJob(j) }, [
      jobThumb(j),
      el("span", { class: "list-row__text" }, [el("b", { text: jobTitle(j) }), el("span", { class: "muted", text: jobSub(j) })]),
      el("span", { class: "more-btn", "aria-hidden": "true" }, [icon("more", 18)]),
    ])));
}

// ------------------------------------------------------------------ «Студия»

// Экран телефона в карточке: кадр последнего готового ролика. Ставится только
// после загрузки картинки — до неё (и если кадра нет) виден нарисованный.
function renderStudio() {
  const phone = $("#studio-phone");
  const last = state.jobs.find((j) => j.thumb_url && !isCover(j));
  const url = last ? thumbOf(last) : "";
  // Стопка у строки «Обложка» — превью первых трёх стилей.
  const stack = $("#cover-stack");
  const styles = (state.boot.cover && state.boot.cover.styles) || [];
  if (!stack.childElementCount && styles.length) {
    stack.replaceChildren(...styles.slice(0, 3).map((s) => el("img", { src: s.preview, alt: "", loading: "lazy" })));
  }
  if (phone.dataset.url === url) return;
  phone.dataset.url = url;
  phone.classList.remove("has-image");
  phone.style.backgroundImage = "";
  if (!url) return;
  const img = new Image();
  img.onload = () => {
    if (phone.dataset.url !== url) return;
    phone.style.backgroundImage = `url("${url}")`;
    phone.classList.add("has-image");
  };
  img.src = url;
}

// ------------------------------------------------------------------ «Результаты»

const JOB_FILTERS = {
  all: () => true,
  reels: (j) => !isCover(j),
  covers: (j) => isCover(j),
};

function renderJobFilter() {
  $("#jobs-filter").replaceChildren(...Object.keys(JOB_FILTERS).map((key) =>
    el("button", {
      type: "button", role: "radio", class: key === state.jobsFilter ? "is-active" : "",
      "aria-checked": key === state.jobsFilter ? "true" : "false", text: tr(`jobs.${key}`),
      onclick: () => { state.jobsFilter = key; haptic(); renderJobs(); },
    })));
}

function renderJobs() {
  const box = $("#jobs");
  renderJobFilter();
  if (!state.jobsLoaded) {
    box.replaceChildren(...[0, 1, 2].map(() => el("div", { class: "skeleton" })));
    return;
  }
  const jobs = state.jobs.filter(JOB_FILTERS[state.jobsFilter]);
  if (!jobs.length) {
    const none = !state.jobs.length;
    box.replaceChildren(el("div", { class: "card empty" }, [
      el("b", { text: tr(none ? "jobs.empty" : "jobs.empty_filter") }),
      none ? el("p", { class: "muted", text: tr("jobs.empty_hint") }) : null,
      el("button", { class: "btn-soft", type: "button", text: tr("jobs.to_edit"), onclick: () => go("edit") }),
    ]));
    return;
  }
  // Ролики идут по дням: над первым роликом каждого дня — его дата.
  const out = [];
  let day = null;
  for (const j of jobs) {
    const d = j.created_at ? new Date(j.created_at).toDateString() : "";
    if (d !== day) {
      day = d;
      if (d) out.push(el("div", { class: "day-label", text: fmtDay(j.created_at) }));
    }
    out.push(jobRow(j));
  }
  box.replaceChildren(...out);
}

// Строка «Результатов»: миниатюра, название, срок хранения и кнопка «прислать
// в чат». У ролика в работе под строкой — этап и полоса, у упавшего — причина.
function jobRow(j) {
  const text = el("span", { class: "list-row__text" }, [
    el("b", { text: jobTitle(j) }),
    el("span", { class: "muted", text: jobSub(j) }),
  ]);
  const ready = playable(j);
  const main = ready
    ? el("button", { class: "job-row__main", type: "button", onclick: () => openPlayer(j) }, [jobThumb(j), text])
    : el("div", { class: "job-row__main" }, [jobThumb(j), text]);
  const row = el("div", { class: `card job-row job-row--${j.status}` }, [main]);
  if (j.editable) {
    row.append(el("button", {
      class: "round-act", type: "button", "aria-label": tr("jobs.edit"), title: tr("jobs.edit"),
      onclick: () => openEditor(j.id),
    }, [icon("pencil", 18)]));
  }
  if (ready) {
    row.append(el("button", {
      class: "round-act", type: "button", "aria-label": tr("jobs.send"), title: tr("jobs.send"),
      onclick: (ev) => sendToChat(j, ev.currentTarget),
    }, [icon("download", 18)]));
  }
  const more = [];
  if (isActive(j)) {
    if (j.stage) more.push(el("div", { class: "muted", text: j.stage }));
    more.push(el("div", { class: "bar" }, [el("i", { style: `width:${Math.round((j.progress || 0) * 100)}%` })]));
  } else if (j.status === "failed") {
    if (j.error) more.push(el("div", { class: "muted", text: j.error }));
    if (pays(state.boot.user)) more.push(el("div", { class: "muted", text: tr("jobs.refunded") }));
  } else if (j.purged) {
    more.push(el("div", { class: "muted", text: tr("jobs.purged") }));
  }
  if (more.length) row.append(el("div", { class: "job-row__more" }, more));
  return row;
}

function renderActivity() {
  const active = state.jobs.some(isActive);
  for (const dot of $$("[data-active-dot]")) dot.hidden = !active;
  renderBell();
}

// ------------------------------------------------------------------ уведомления

// Колокольчик в шапке: готовые и упавшие ролики, свежие сверху. Точка горит,
// пока есть ролик новее последнего просмотренного — отметка лежит на устройстве.
const NOTIF_KEY = "reel-notif-seen";

function notifItems() {
  return state.jobs.filter((j) => j.status === "done" || j.status === "failed").slice(0, 20);
}
function notifSeen() {
  try { return localStorage.getItem(NOTIF_KEY) || ""; } catch (_) { return ""; }
}
function renderBell() {
  const latest = notifItems()[0];
  $("#bell-dot").hidden = !(latest && latest.created_at && latest.created_at > notifSeen());
}

function openNotifications() {
  haptic();
  const items = notifItems();
  if (items[0] && items[0].created_at) {
    try { localStorage.setItem(NOTIF_KEY, items[0].created_at); } catch (_) { /* не критично */ }
  }
  renderBell();
  if (!items.length) {
    openSheet(tr("notif.title"), el("p", { class: "muted empty-line", text: tr("notif.empty") }));
    return;
  }
  openSheet(tr("notif.title"), items.map((j) => {
    const failed = j.status === "failed";
    const when = [fmtWhen(j.created_at), failed && pays(state.boot.user) ? tr("notif.failed_sub") : null].filter(Boolean).join(" · ");
    return el("button", {
      class: "history-row", type: "button",
      onclick: () => { closeSheet(); openJob(j); },
    }, [
      jobThumb(j),
      el("span", { class: "list-row__text" }, [
        el("b", { text: tr(failed ? "notif.failed" : (isCover(j) ? "cover.ready" : "notif.done")) }),
        el("span", { class: "muted", text: when }),
      ]),
      icon("chevron", 18, "chev"),
    ]);
  }));
}

let jobsRefresh = 0;

async function loadJobs() {
  const request = ++jobsRefresh;
  try {
    const data = await api("/api/jobs");
    if (request !== jobsRefresh) return;
    const sig = (list) => JSON.stringify(list.map((j) => [j.id, j.status, j.progress, j.stage, j.watermarked]));
    const changed = !state.jobsLoaded || sig(data.jobs) !== sig(state.jobs);
    state.jobs = data.jobs;
    state.jobsLoaded = true;
    state.boot.user.balance = data.balance;
    if (typeof data.clean_export_unlocked === "boolean")
      state.boot.user.clean_export_unlocked = data.clean_export_unlocked;
    renderBalance();
    renderActivity();
    // Перерисовываем только при изменениях: иначе плеер готового ролика
    // сбрасывался бы каждые три секунды посреди просмотра.
    if (changed) {
      if (state.screen === "videos") renderJobs();
      if (state.screen === "home") renderHome();
      if (state.screen === "studio") renderStudio();
      if (state.screen === "cover") renderCover();
    }
    maybeTrialOffer();
  } catch (e) {
    if (request === jobsRefresh && state.screen === "videos") toast(e.message);
  }
  if (request === jobsRefresh) schedulePoll();
}

function schedulePoll() {
  clearTimeout(state.pollTimer);
  if (state.jobs.some(isActive)) state.pollTimer = setTimeout(loadJobs, 3000);
}

// ------------------------------------------------------------------ «Тарифы»

// Пакеты токенов как их прислал сервер: «популярный» и честная выгода
// посчитаны там (`server._packages_view`), здесь только рисуем.
function packageFacts() {
  const packs = state.boot.packages || [];
  return state.boot.user.clean_export_unlocked ? packs.filter((p) => !p.starter) : packs;
}

function renderTariffs() {
  const hint = $("#trial-tariff-hint");
  if (hint) {
    hint.hidden = !state.trialTarget || state.boot.user.clean_export_unlocked;
    hint.textContent = tr("trial.pay_hint");
  }
  const facts = packageFacts();
  if (state.pkg === null || !facts.some((p) => p.tokens === state.pkg)) {
    const pop = facts.find((p) => p.starter) || facts.find((p) => p.popular) || facts[0];
    state.pkg = pop ? pop.tokens : null;
  }
  $("#packages").replaceChildren(...facts.map((p) => {
    const on = p.tokens === state.pkg;
    return el("button", {
      class: "package", type: "button", role: "radio", "aria-checked": on ? "true" : "false",
      onclick: () => { state.pkg = p.tokens; haptic(); renderTariffs(); },
    }, [
      el("span", { class: `radio${on ? " is-on" : ""}` }),
      el("span", { class: "package__main" }, [
        p.starter ? el("span", { class: "badge", text: tr("trial.starter") }) :
          p.popular ? el("span", { class: "badge", text: tr("pkg.popular") }) : null,
        el("span", { class: "package__amount" }, [el("b", { text: String(p.tokens) }), el("span", { class: "muted", text: tokensWord(p.tokens) })]),
        el("span", { class: "muted", text: p.starter ? tr("trial.starter_terms", { n: p.tokens }) :
          tr("pkg.per", { n: p.videos, w: videosWord(p.videos) }) }),
      ]),
      el("span", { class: "package__price" }, [
        el("b", { text: p.starter && (state.boot.pay_methods || []).some((m) => m.key === "sbp") && state.payMethod !== "stars"
          ? `${fmtRub(p.rub)} ₽` : `${p.stars} ⭐` }),
        p.starter ? ((state.boot.pay_methods || []).some((m) => m.key === "sbp")
          ? el("span", { class: "muted", text: state.payMethod === "stars" ? `${fmtRub(p.rub)} ₽ · СБП` : `${p.stars} ⭐` }) : null)
          : p.rub ? el("span", { class: "muted", text: tr("pkg.rub", { n: fmtRub(p.rub) }) }) : null,
        p.save > 0 ? el("span", { class: "package__save", text: tr("pkg.save", { n: p.save }) }) : null,
      ]),
    ]);
  }));
  const chosen = facts.find((p) => p.tokens === state.pkg);
  const method = renderPayMethods(chosen);
  const stars = method && method.key === "stars";
  $("#pay-title").textContent = !chosen || !method ? ""
    : (stars ? tr("pay.button", { n: chosen.stars })
      : tr("pay.button_rub", { n: `${method.approx ? "≈ " : ""}${fmtRub(chosen.rub)}` }));
  $("#pay-sub").textContent = chosen ? tr("pay.sub", { n: chosen.tokens, w: tokensWord(chosen.tokens) }) : "";
  const pending = activeWata();
  $("#pay").hidden = !chosen || !method || !!pending;
  renderWataResume();
}

// Способы оплаты как их прислал сервер: СБП через WATA и звёзды.
// Способ с порогом выше цены пакета виден, но выбрать его нельзя — подпись
// «от N ₽» объясняет почему. → выбранный способ или null.
function renderPayMethods(pkg) {
  const list = state.boot.pay_methods || [{ key: "stars", kind: "stars", min_rub: 0 }];
  const usable = (m) => !pkg || !m.min_rub || (pkg.rub || 0) >= m.min_rub;
  if (!list.some((m) => m.key === state.payMethod && usable(m))) {
    const first = list.find(usable);
    state.payMethod = first ? first.key : null;
  }
  $("#pay-methods").replaceChildren(...list.map((m) => {
    const ok = usable(m);
    const on = ok && m.key === state.payMethod;
    const rub = pkg && pkg.rub ? `${m.approx ? "≈ " : ""}${fmtRub(pkg.rub)} ₽` : "";
    const price = !pkg ? "" : (m.kind === "stars" ? `${pkg.stars} ⭐` : rub);
    return el("button", {
      class: `pay-method${ok ? "" : " is-off"}`, type: "button", role: "radio",
      "aria-checked": on ? "true" : "false", "aria-disabled": ok ? "false" : "true",
      onclick: () => { if (!ok) return; state.payMethod = m.key; haptic(); renderTariffs(); },
    }, [
      el("span", { class: `radio${on ? " is-on" : ""}` }),
      el("span", { class: "pay-method__name", text: tr(`method.${m.key}`) }),
      el("span", { class: "muted pay-method__price", text: ok ? price : tr("method.from", { n: fmtRub(m.min_rub) }) }),
    ]);
  }));
  return list.find((m) => m.key === state.payMethod) || null;
}

// Оплата через WATA: заказ на сервере → страница оплаты в браузере → статус
// спрашиваем у сервера. Сам сервер узнаёт об оплате фоновым опросом WATA (её
// лимит — запрос раз в 45 секунд), поэтому токены приходят в пределах минуты
// после оплаты. Возврат из браузера сам по себе ничего не подтверждает.
// The payable URL only comes from an authorized response in this page.
// Store the order id only; after reload the server can confirm status but cannot retrieve the URL.
let wataPending = null;
let wataWatch = null;
let wataCheck = null;
const wataId = (id) => typeof id === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id);
function wataUrl(value) {
  try {
    const u = new URL(value);
    // WATA's API owns the returned checkout address; its exact hosted path
    // is not a public contract. Never derive a URL from any client input.
    return u.protocol === "https:" && u.hostname && !u.username && !u.password ? u.href : null;
  } catch (_) { return null; }
}
const wataOwner = () => String(state.boot?.user?.id ?? "");
const wataKey = () => "cliply-wata-order:" + wataOwner();
function activeWata() { return wataPending && wataPending.owner === wataOwner() ? wataPending : null; }
function rememberWata(p) {
  wataPending = p;
  try { sessionStorage.setItem(wataKey(), p.id); } catch (_) {}
}
function clearWata(p) {
  if (activeWata() !== p) return;
  if (wataWatch) wataWatch.stop();
  wataPending = null;
  try { if (sessionStorage.getItem(wataKey()) === p.id) sessionStorage.removeItem(wataKey()); } catch (_) {}
  if (state.screen === "tariffs") renderTariffs();
}
function renderWataResume() {
  const p = activeWata(), box = $("#wata-resume"), button = $("#wata-resume-button");
  box.hidden = !p;
  if (!p) { button.hidden = true; return; }
  const live = p.verified && p.linkOpen && Date.now() < p.validUntil;
  $("#wata-resume-status").textContent = tr(!p.verified ? "pay.resume_check"
    : !live ? "pay.resume_expired" : p.url ? "pay.resume_live" : "pay.resume_wait");
  button.hidden = !(live && p.url);
}
function restoreWata() {
  if (activeWata()) return;
  let id;
  try { id = sessionStorage.getItem(wataKey()); } catch (_) {}
  if (!wataId(id)) return;
  const p = { owner: wataOwner(), id, url: null, tokens: null, verified: false, validUntil: 0, linkOpen: false };
  rememberWata(p);
  watchWata(p);
}
async function checkWata(p) {
  if (activeWata() !== p) return;
  if (wataCheck?.p === p) return wataCheck.promise;
  const promise = (async () => {
    try {
      const st = await api("/api/wata/orders/" + p.id);
      if (activeWata() !== p) return;
      if (!Number.isSafeInteger(st.tokens) || st.tokens <= 0 || (p.tokens !== null && p.tokens !== st.tokens)) {
        p.verified = false; p.linkOpen = false; return;
      }
      p.tokens = st.tokens;
      if (st.credited) {
        clearWata(p);
        haptic("success");
        await refreshBoot();
        toast(tr("pay.credited", { n: st.tokens, w: tokensWord(st.tokens) }));
        return;
      }
      if (st.final) {
        clearWata(p);
        if (st.status !== "mismatch" && st.status !== "paid") popup(tr("pay.failed"), tr("pay.not_paid"));
        return;
      }
      const expiry = Date.parse(st.expires_at), now = Date.parse(st.server_now);
      p.verified = true;
      p.linkOpen = st.link_open === true && Number.isFinite(expiry) && Number.isFinite(now) && expiry > now;
      p.validUntil = p.linkOpen ? Date.now() + (expiry - now) : 0;
      if (!p.linkOpen) p.url = null;
      if (state.screen === "tariffs") renderTariffs();
    } catch (e) {
      if (activeWata() !== p) return;
      if (e.status === 404 || e.status === 403) clearWata(p);
      else { p.verified = false; p.linkOpen = false; if (state.screen === "tariffs") renderTariffs(); }
    }
  })();
  wataCheck = { p, promise };
  try { await promise; } finally { if (wataCheck?.promise === promise) wataCheck = null; }
}
async function resumeWata(p) {
  if (activeWata() !== p) return;
  await checkWata(p);
  if (activeWata() !== p) return;
  const url = p.url && wataUrl(p.url);
  if (!p.verified || !p.linkOpen || Date.now() >= p.validUntil || !url) {
    popup(tr("pay.title"), tr("pay.resume_unavailable")); return;
  }
  if (tg && tg.openLink) tg.openLink(url);
  else window.open(url, "_blank", "noopener,noreferrer");
}
async function existingWata(tokens) {
  const p = activeWata();
  if (!p) return false;
  await checkWata(p);
  // Even if the earlier checkout just settled, consume this click. A new
  // order needs a fresh intentional click on the now-unblocked payment CTA.
  if (activeWata() === p) { renderWataResume(); toast(tr("pay.resume_wait")); }
  return true;
}
async function buyWata(tokens) {
  haptic();
  if (await existingWata(tokens)) return;
  toast(tr("pay.opening"));
  let order;
  try {
    order = await api("/api/wata/orders", { method: "POST", body: { tokens } });
  } catch (e) {
    hideToast();
    if (e.status === 409) {
      await refreshBoot().catch(() => {});
      if (e.data?.code === "pay.starter_pending" && await existingWata(tokens)) return;
      if (state.screen === "tariffs") renderTariffs();
    }
    popup(tr("err.title"), e.message);
    return;
  }
  if (!wataId(order.order_id) || order.tokens !== tokens) {
    popup(tr("err.title"), tr("pay.resume_unavailable")); return;
  }
  const p = { owner: wataOwner(), id: order.order_id, url: wataUrl(order.url), tokens,
    verified: false, linkOpen: false, validUntil: 0 };
  rememberWata(p);
  if (state.screen === "tariffs") renderTariffs();
  watchWata(p);
  await resumeWata(p);
}
function watchWata(p) {
  if (wataWatch) wataWatch.stop();
  const started = Date.now();
  let timer = null, stopped = false, checking = false;
  const stop = () => { stopped = true; clearTimeout(timer); document.removeEventListener("visibilitychange", now); };
  const check = async () => {
    if (stopped || checking || activeWata() !== p) return;
    checking = true;
    clearTimeout(timer);
    try { await checkWata(p); }
    finally {
      checking = false;
      if (!stopped && activeWata() === p && Date.now() - started < 75 * 60 * 1000) timer = setTimeout(check, 4000);
    }
  };
  const now = () => { if (document.visibilityState === "visible") { clearTimeout(timer); check(); } };
  document.addEventListener("visibilitychange", now);
  wataWatch = { stop };
  timer = setTimeout(check, 0);
}

async function buy(tokens) {
  haptic();
  if (await existingWata(tokens)) return;
  if (!tg || !tg.openInvoice) { popup(tr("pay.title"), tr("pay.update")); return; }
  let link;
  try {
    link = (await api("/api/invoice", { method: "POST", body: { tokens } })).link;
  } catch (e) {
    if (e.status === 409) {
      await refreshBoot().catch(() => {});
      if (e.data?.code === "pay.starter_pending" && await existingWata(tokens)) return;
      if (state.screen === "tariffs") renderTariffs();
    }
    popup(tr("err.title"), e.message);
    return;
  }
  const before = state.boot.user.balance;
  const beforeUnlocked = state.boot.user.clean_export_unlocked;
  tg.openInvoice(link, async (status) => {
    if (status !== "paid") {
      if (status === "failed") popup(tr("pay.failed"), tr("pay.failed_text"));
      return;
    }
    haptic("success");
    toast(tr("pay.crediting"));
    // Зачисляет бот по сообщению Telegram об оплате, а не этот ответ клиента,
    // поэтому ждём, пока баланс действительно вырастет.
    for (let i = 0; i < 15; i += 1) {
      await refreshBoot();
      if (state.boot.user.balance > before || (!beforeUnlocked && state.boot.user.clean_export_unlocked)) { toast(tr("pay.credited", { n: tokens, w: tokensWord(tokens) })); return; }
      await new Promise((r) => setTimeout(r, 1000));
    }
    toast(tr("pay.later"));
  });
}

// ------------------------------------------------------------------ редактор сцен

// Ролик открыт в редакторе: сцены с сервера (`/api/jobs/<id>/scenes`) и правки
// поверх них. Сервер получает только правки — новый монтажный лист собирает он
// сам (`core/edit.py`), здесь лишь показ и ввод.
const editor = {
  jobId: null,
  data: null,
  edits: { scenes: {} },
  musicFiles: new Map(),
  preset: null,
  accent: null,
  grade: true,
  photoThumbs: new Map(),
  past: [],
  future: [],
  current: 0,
  busy: false,
  // «Вырезать»: разрезы на ленте (только разметка экрана), выбранный кусок, масштаб.
  splits: [],
  pick: null,
  zoom: 3,
  // До этого момента прокрутка ленты карточек — наша собственная, а не палец:
  // на неё текущую сцену не переключаем, иначе лента и плеер гоняют друг друга.
  quietUntil: 0,
};

function openEditor(jobId) {
  haptic();
  editor.jobId = jobId;
  editor.data = null;
  go("editor");
}

function edSnapshot() {
  return JSON.stringify({ edits: editor.edits, preset: editor.preset, accent: editor.accent, grade: editor.grade });
}
function edRestore(raw) {
  const saved = JSON.parse(raw);
  editor.edits = saved.edits;
  editor.preset = saved.preset;
  editor.accent = saved.accent;
  editor.grade = saved.grade;
}
// Любая правка идёт через это место: так у неё есть «отменить».
function edCommit(change) {
  const before = edSnapshot();
  change();
  if (edSnapshot() === before) return;
  editor.past.push(before);
  editor.future = [];
  haptic();
  const video = $("#ed-video");
  if (video && !video.paused) video.pause();
  renderEditor();
}
function edUndo() {
  if (!editor.past.length) return;
  editor.future.push(edSnapshot());
  edRestore(editor.past.pop());
  haptic();
  renderEditor();
}
function edRedo() {
  if (!editor.future.length) return;
  editor.past.push(edSnapshot());
  edRestore(editor.future.pop());
  haptic();
  renderEditor();
}

function edDirty() {
  return edChanges() > 0;
}

// Сцена, какой она станет после правок.
function edScene(n) {
  const s = editor.data.scenes[n];
  const e = editor.edits.scenes[s.i] || {};
  const cut = new Set(e.cut || []);
  const words = s.words.filter((w) => !cut.has(w.idx));
  const base = words.map((w) => w.text).join(" ");
  let media = s.media;
  if (e.media) media = e.media.op === "set" ? { custom: true, word: words[0] ? words[0].text : "" } : null;
  const photos = e.media ? (e.media.keys || []) : (s.photo_keys || []);
  return {
    s, e, cut, words, base,
    // Скрытая сцена — речь без текста в кадре (вшитые субтитры исходника,
    // выключенная галочка): текст появится, если его показать или написать.
    shown: !s.hidden || !!e.show || !!e.text,
    text: e.text !== undefined ? e.text : base,
    position: e.position || s.position,
    size: e.size || s.size,
    media, photos,
    photoLabel: photos.length > 1 ? tr("ed.photos", { n: photos.length }) : tr("ed.own_picture"),
  };
}

// Записать правку сцены; правка, вернувшая сцену к исходному виду, стирается.
function edPatch(n, patch) {
  edCommit(() => {
    const s = editor.data.scenes[n];
    const e = { ...(editor.edits.scenes[s.i] || {}), ...patch };
    for (const k of Object.keys(e)) if (e[k] === undefined) delete e[k];
    if (e.cut && !e.cut.length) delete e.cut;
    if (e.position === s.position) delete e.position;
    if (e.size === s.size) delete e.size;
    // Своё фото поставили и убрали на сцене, где картинки не было, — правки нет.
    if (e.media && e.media.op === "remove" && !s.media) delete e.media;
    if (e.media?.op === "set" && JSON.stringify(e.media.keys) === JSON.stringify(s.photo_keys)) delete e.media;
    const cut = new Set(e.cut || []);
    const base = s.words.filter((w) => !cut.has(w.idx)).map((w) => w.text).join(" ");
    if (s.hidden) {
      // Текст скрытой сцены: тот же, что звучит, — «показать как есть»; свой —
      // показывается сам; стёртый — сцена снова без текста.
      if (e.text !== undefined) {
        const typed = e.text.trim().replace(/\s+/g, " ");
        if (!typed) { delete e.text; delete e.show; } else if (typed === base) e.show = true; else delete e.show;
      }
      if (!e.show) delete e.show;
      if (!base) delete e.show;
      // Место и размер есть только у текста, который в кадре.
      if (!e.show && !e.text) { delete e.position; delete e.size; }
    }
    if (e.text !== undefined && e.text.trim().replace(/\s+/g, " ") === base) delete e.text;
    if (Object.keys(e).length) editor.edits.scenes[s.i] = e;
    else delete editor.edits.scenes[s.i];
  });
}

async function loadEditor() {
  const box = $("#ed-cards");
  editor.edits = { scenes: {} };
  editor.musicFiles.clear();
  editor.past = [];
  editor.future = [];
  editor.current = 0;
  editor.photoThumbs = new Map();
  editor.trimMode = false;
  editor.splits = [];
  editor.pick = null;
  renderEdTrim();
  $("#ed-count").textContent = "";
  $("#ed-line").replaceChildren();
  box.replaceChildren(el("div", { class: "skeleton ed-card" }));
  renderEdBuild();
  const id = editor.jobId;
  let data;
  try {
    data = await api(`/api/jobs/${id}/scenes`);
  } catch (e) {
    if (state.screen !== "editor" || editor.jobId !== id) return;
    popup(tr("err.title"), e.message);
    goBack();
    return;
  }
  if (state.screen !== "editor" || editor.jobId !== id) return;
  editor.data = data;
  editor.preset = data.preset;
  editor.accent = data.accent;
  editor.grade = data.grade !== false;
  // Ленту кадров для «Вырезать» сервер снимает при первом запросе (до полуминуты
  // на длинном ролике) — просим её сразу, к нажатию «Вырезать» она уже готова.
  if (data.strip && data.strip.url) new Image().src = data.strip.url;
  edAttachVideo();
  renderEditor();
}

function edAttachVideo(at = 0.1) {
  const url = editor.data && editor.data.job.video_url;
  $("#ed-player").classList.add("is-loading");
  // `#t=…` — плеер показывает кадр, а не чёрный прямоугольник, ещё до запуска.
  $("#ed-video").src = url ? `${url}#t=${Math.max(0.1, at).toFixed(2)}` : "";
}

function edStop() {
  const video = $("#ed-video");
  if (!video) return;
  video.pause();
  video.removeAttribute("src");
  video.load();
}

function edTime(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function renderEdBuild() {
  const btn = $("#ed-build");
  btn.classList.toggle("is-on", edDirty() && !editor.busy);
  btn.disabled = editor.busy;
  $("#ed-undo").disabled = !editor.past.length;
  $("#ed-redo").disabled = !editor.future.length;
}

function renderEditor() {
  renderEdBuild();
  const d = editor.data;
  if (!d) return;
  if (!d.scenes.length) {
    $("#ed-cards").replaceChildren(el("div", { class: "card ed-card empty" }, [el("b", { text: tr("ed.no_scenes") })]));
    renderEdPreview();
    return;
  }
  editor.current = Math.min(editor.current, d.scenes.length - 1);
  const box = $("#ed-cards");
  // Цвет выделенного слова на карточках — тот же, что в ролике.
  box.style.setProperty("--ed-accent", edAccentColor());
  box.replaceChildren(...d.scenes.map((_, n) => edCard(n)));
  // Лента встаёт на текущую карточку, а не на прежнюю прокрутку: у скрытой
  // ленты (экран тарифов) прокрутка обнуляется.
  const card = box.children[editor.current];
  jumpTo(box, card ? card.offsetLeft - (box.clientWidth - card.offsetWidth) / 2 : 0);
  renderEdLine();
  renderEdCount();
  renderEdTrim();
}

// Цвет выделенного слова, каким он будет после сборки: выбранный в «Общих»,
// а у «как в теме» — цвет самой темы.
function edAccentColor() {
  const chosen = (state.boot.accents || []).find((a) => a.key === editor.accent);
  const preset = (state.boot.presets || []).find((p) => p.name === editor.preset);
  return (chosen && chosen.color) || (preset && preset.colors.accent) || "#F3D28F";
}

// Сколько всего правок: по сценам плюс общие (стиль, цвет, заголовок, музыка,
// цветокоррекция) и убранные оформления.
function edChanges() {
  const d = editor.data;
  if (!d) return 0;
  return Object.keys(editor.edits.scenes).length + (editor.edits.title !== undefined ? 1 : 0)
    + edTrims().length + edDropped().length
    + (editor.edits.music || editor.edits.music_track || editor.edits.music_upload || editor.edits.music_auto || editor.edits.music_volume !== undefined ? 1 : 0)
    + (editor.preset !== d.preset ? 1 : 0) + (editor.accent !== d.accent ? 1 : 0)
    + (editor.grade !== d.grade ? 1 : 0);
}

// ------------------------------------------------------------------ оформление сцен

// Смена раскладки кадра на несколько секунд — смена фона, доска, лист, рамка
// телефона (`core/edit.layouts_of`). Кирилл 11.12.2026: «белый фон появляется…
// я не смогу его вообще убрать». Здесь его убирают: правка `drop_layouts`.
function edDropped() {
  return editor.edits.drop_layouts || [];
}

function edLayoutsIn(s) {
  return ((editor.data && editor.data.layouts) || []).filter((l) => l.start < s.end - 0.05 && l.end > s.start + 0.05);
}

function edLayoutName(l) {
  return tr(`ed.layout.${l.layout}`) === `ed.layout.${l.layout}` ? l.layout : tr(`ed.layout.${l.layout}`);
}

function edLayoutSheet(l) {
  const off = edDropped().includes(l.n);
  const name = edLayoutName(l);
  openSheet(tr("ed.layout"), [
    el("p", { class: "muted small", text: tr(off ? "ed.layout_back_hint" : "ed.layout_hint", { l: name }) }),
    el("button", {
      class: off ? "cta cta--slim" : "btn-soft ed-remove", type: "button",
      text: tr(off ? "ed.layout_keep" : "ed.layout_remove"),
      onclick: () => {
        closeSheet();
        edCommit(() => {
          const left = edDropped().filter((n) => n !== l.n);
          if (!off) left.push(l.n);
          if (left.length) editor.edits.drop_layouts = left.sort((a, b) => a - b);
          else delete editor.edits.drop_layouts;
        });
      },
    }),
  ]);
}

// Предпросмотр текущей сцены поверх кадра. Готовое видео правок не знает —
// субтитр в нём прежний, — поэтому кадр затемняется и поверх рисуется сцена
// такой, какой её соберёт сервер: текст, место, размер, цвет выделения.
function renderEdPreview() {
  const d = editor.data;
  const box = $("#ed-preview");
  const hint = $("#ed-hint");
  const total = edChanges();
  hint.hidden = !total;
  // Цена сборки — до нажатия, а не после него.
  const price = d && d.cost ? ` ${tr("ed.hint_cost", { c: tokensText(d.cost) })}` : "";
  hint.textContent = total ? tr("ed.hint", { n: total }) + price : "";
  if (!d || !d.scenes.length) { box.hidden = true; return; }
  const v = edScene(editor.current);
  const global = editor.preset !== d.preset || editor.accent !== d.accent
    || editor.grade !== d.grade || editor.edits.music !== undefined || editor.edits.music_track !== undefined
    || editor.edits.music_upload !== undefined || editor.edits.music_auto !== undefined || editor.edits.music_volume !== undefined;
  const gone = edLayoutsIn(v.s).some((l) => edDropped().includes(l.n));
  const touched = Object.keys(v.e).length > 0 || gone;
  box.hidden = !(touched || global);
  if (box.hidden) return;
  box.dataset.position = v.position === "auto" ? (v.s.position === "auto" ? "bottom" : v.s.position) : v.position;
  box.dataset.size = v.size;
  const text = $("#ed-preview-text");
  const accent = edAccentColor();
  if (!v.shown) {
    text.replaceChildren(tr("ed.no_text"));
  } else if (v.e.text !== undefined) {
    text.replaceChildren(v.text || tr("ed.no_text"));
  } else {
    text.replaceChildren(...v.words.flatMap((w, k) => [
      k ? " " : null,
      el("span", { text: w.text, style: w.em ? `color:${accent}` : null }),
    ]).filter(Boolean));
    if (!v.words.length) text.replaceChildren(tr("ed.no_text"));
  }
  const notes = [];
  if (v.cut.size) notes.push(tr("ed.preview_cut", { w: v.s.words.filter((w) => v.cut.has(w.idx)).map((w) => w.text).join(" ") }));
  if (v.e.media) notes.push(v.media ? v.photoLabel : tr("ed.remove_pic"));
  if (gone) notes.push(tr("ed.layout_gone"));
  if (global) notes.push(tr("ed.global"));
  $("#ed-preview-note").textContent = notes.join(" · ");
}

function renderEdCount() {
  const d = editor.data;
  $("#ed-count").textContent = d && d.scenes.length ? tr("ed.scene_of", { n: editor.current + 1, m: d.scenes.length }) : "";
  for (const [n, seg] of [...$("#ed-line").querySelectorAll(".ed-seg")].entries()) {
    seg.classList.toggle("is-active", n === editor.current);
  }
  for (const [n, card] of [...$("#ed-cards").children].entries()) card.classList.toggle("is-active", n === editor.current);
  renderEdPreview();
}

// Шкала: отрезок на сцену, бегунок — время плеера.
function renderEdLine() {
  const d = editor.data;
  const total = d.duration || 1;
  const line = $("#ed-line");
  line.replaceChildren(...[
    ...d.scenes.map((s, n) => {
      const view = edScene(n);
      return el("i", {
        class: `ed-seg${view.words.length ? "" : " is-gone"}${view.shown ? "" : " is-hidden"}`,
        style: `left:${(s.start / total) * 100}%;width:${Math.max(0.6, ((s.end - s.start) / total) * 100)}%`,
      });
    }),
    ...edTrims().map(([a, b]) => el("i", {
      class: "ed-cut", style: `left:${(a / total) * 100}%;width:${((b - a) / total) * 100}%`,
    })),
    editor.trimMode && editor.pick ? el("i", {
      class: "ed-sel", style: `left:${(editor.pick.a / total) * 100}%;width:${((editor.pick.b - editor.pick.a) / total) * 100}%`,
    }) : null,
    el("i", { class: "ed-knob", id: "ed-knob" }),
  ].filter(Boolean));
  syncEdClock();
}

function syncEdClock() {
  const d = editor.data;
  const video = $("#ed-video");
  if (!d) return;
  const total = d.duration || video.duration || 0;
  const now = Math.min(video.currentTime || 0, total);
  $("#ed-time").textContent = `${edTime(now)} / ${edTime(total)}`;
  const knob = $("#ed-knob");
  if (knob && total) knob.style.left = `${(now / total) * 100}%`;
  edStripFollow(now);
}

function edSceneAt(time) {
  const scenes = editor.data.scenes;
  let found = 0;
  for (let n = 0; n < scenes.length; n += 1) if (scenes[n].start <= time + 0.05) found = n;
  return found;
}

function edSetCurrent(n, { seek = false, scroll = false } = {}) {
  const d = editor.data;
  if (!d || !d.scenes[n]) return;
  editor.current = n;
  renderEdCount();
  if (seek) {
    const video = $("#ed-video");
    try { video.currentTime = Math.min(d.scenes[n].start + 0.02, Math.max(0, (video.duration || d.duration) - 0.05)); } catch (_) { /* видео ещё не готово */ }
    syncEdClock();
  }
  if (scroll) {
    const box = $("#ed-cards");
    const card = box.children[n];
    if (card) {
      editor.quietUntil = Date.now() + 700;
      const to = card.offsetLeft - (box.clientWidth - card.offsetWidth) / 2;
      try { box.scrollTo({ left: to, behavior: "smooth" }); } catch (_) { box.scrollLeft = to; }
    }
  }
}

function edRow(label, value, onclick, disabled) {
  return el("button", { class: "ed-row", type: "button", disabled: !!disabled, onclick }, [
    el("span", { class: "ed-row__label", text: label }),
    value ? el("span", { class: "ed-row__value muted", text: value }) : null,
    icon("chevron", 18, "chev"),
  ]);
}

function edCard(n) {
  const v = edScene(n);
  const textBox = el("button", { class: "ed-text", type: "button", onclick: () => edTextSheet(n) }, [
    el("span", { class: `ed-text__value${v.text && v.shown ? "" : " is-empty"}` },
      // Выделенное слово — цветом, как в ролике; у переписанного текста выделение расставит сервер.
      v.e.text === undefined && v.words.length
        ? v.words.flatMap((w, k) => [k ? " " : null, el("span", { class: w.em ? "ed-accent" : "", text: w.text })])
        : [v.text || tr("ed.no_text")]),
    icon("pencil", 17, "ed-text__pen"),
  ]);
  const mediaValue = v.photos.length > 1 ? v.photoLabel : v.media ? tr(v.media.custom ? "ed.media_own" : "ed.media_pic") : "";
  const rows = [
    edRow(tr("ed.cut_words"), v.cut.size ? tr("ed.cut_n", { n: v.cut.size }) : "", () => edCutSheet(n)),
    edRow(tr("ed.media"), mediaValue, () => edMediaSheet(n), !v.words.length && !v.media),
  ];
  for (const l of edLayoutsIn(v.s)) {
    const off = edDropped().includes(l.n);
    rows.push(edRow(tr("ed.layout"), edLayoutName(l) + (off ? ` · ${tr("ed.layout_off")}` : ""), () => edLayoutSheet(l)));
  }
  if (v.s.hidden) {
    rows.push(edRow(tr("ed.show_text"), tr(v.shown ? "ed.show.on" : "ed.show.off"),
      () => edPatch(n, v.shown ? { show: undefined, text: undefined } : { show: true }), !v.words.length));
  }
  if (v.shown) {
    if (v.s.movable) rows.push(edRow(tr("ed.position"), tr(`ed.pos.${v.position}`), () => edChoiceSheet(n, "position", ["auto", "top", "center", "bottom"], "ed.pos.")));
    rows.push(edRow(tr("ed.size"), tr(`ed.size.${v.size}`), () => edChoiceSheet(n, "size", ["s", "m", "l"], "ed.size.")));
  }
  return el("div", {
    class: `card ed-card${n === editor.current ? " is-active" : ""}`,
    onclick: () => { if (n !== editor.current) edSetCurrent(n, { seek: true, scroll: true }); },
  }, [
    el("div", { class: "ed-card__label" }, [
      tr(v.media ? "ed.picture" : v.shown ? "ed.text_scene" : "ed.speech"),
      Object.keys(v.e).length ? el("i", { class: "ed-card__mark", text: tr("ed.changed") }) : null,
    ]),
    textBox,
    v.media
      ? el("div", { class: "ed-card__note muted", text: v.media.custom ? v.photoLabel : tr("ed.on_picture", { w: v.media.word }) })
      : null,
    el("div", { class: "ed-rows" }, rows),
  ]);
}

function edTextSheet(n) {
  const v = edScene(n);
  const limit = (editor.data.limits && editor.data.limits.text) || 160;
  const area = el("textarea", { class: "ed-area", rows: "3", maxlength: String(limit), enterkeyhint: "done" });
  area.value = v.text;
  const count = el("span", { class: "muted small" });
  const sync = () => { count.textContent = `${area.value.length} / ${limit}`; };
  area.addEventListener("input", sync);
  sync();
  openSheet(tr("ed.text_scene"), [
    area,
    el("div", { class: "ed-sheet__foot" }, [count]),
    el("button", { class: "cta cta--slim", type: "button", onclick: () => {
      const text = area.value.trim().replace(/\s+/g, " ");
      closeSheet();
      edPatch(n, { text });
      const fix = edNameFix(v.words.map((w) => w.text), text.split(" "));
      if (fix) toast(tr("ed.fix_spread", fix));
    } },
      [el("span", { class: "cta__title", text: tr("ed.save") })]),
  ]);
  area.focus();
}

// Исправленное название («CJ» → «SJ»): сервер разнесёт его по плашкам и
// другим сценам (`core/edit._spread_fixes`) — человек должен об этом знать.
// Здесь грубая сверка слово в слово; решает всё равно сервер.
function edNameFix(before, after) {
  if (before.length !== after.length) return null;
  const core = (t) => t.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "");
  for (let k = 0; k < before.length; k += 1) {
    const a = core(before[k]);
    const b = core(after[k]);
    if (a && b && a.toLowerCase() !== b.toLowerCase() && /[A-Za-z0-9]/.test(a + b)) return { a, b };
  }
  return null;
}

function edCutSheet(n) {
  const v = edScene(n);
  const cut = new Set(v.cut);
  const chips = el("div", { class: "ed-words" }, v.s.words.map((w) => {
    const chip = el("button", { class: `ed-word${cut.has(w.idx) ? " is-cut" : ""}`, type: "button", text: w.text, "aria-pressed": cut.has(w.idx) ? "true" : "false" });
    chip.addEventListener("click", () => {
      if (cut.has(w.idx)) cut.delete(w.idx); else cut.add(w.idx);
      chip.classList.toggle("is-cut", cut.has(w.idx));
      chip.setAttribute("aria-pressed", cut.has(w.idx) ? "true" : "false");
      haptic();
    });
    return chip;
  }));
  openSheet(tr("ed.cut_words"), [
    el("p", { class: "muted small", text: tr("ed.cut_hint") }),
    chips,
    el("button", {
      class: "cta cta--slim", type: "button",
      // Слова сцены меняются — переписанный текст к ним уже не приложить, он сбрасывается.
      onclick: () => { closeSheet(); edPatch(n, { cut: [...cut].sort((a, b) => a - b), text: undefined }); },
    }, [el("span", { class: "cta__title", text: tr("ed.done") })]),
  ]);
}

// «Вырезать» (`edits.trim`): куски [с, по] в секундах ролика, каким его видит
// человек; сервер переводит их в секунды исходника (`core/edit.py`).
//
// Устроено как в CapCut и VN (Кирилл 11.12.2026: «вот как в капкате хорошо…
// если убирать лишнее, то очень легко и просто; у нас не понимаешь, какие места
// ты удаляешь»). Под плеером — лента кадров ролика, по центру — белая черта.
// Ленту листают пальцем, плеер стоит на кадре под чертой. «Разрезать» ставит
// разрез под чертой; нажатый кусок выделяется, и его можно удалить или вернуть.
// Вырезанное на ленте заштриховано, при просмотре перескакивается. Разрезы —
// только разметка экрана: на сервер уходят куски.
const TRIM_MIN = 0.04;
// Масштаб ленты, точек на секунду ролика; кнопки «крупнее» и «мельче».
const STRIP_ZOOM = [10, 16, 24, 40, 64, 100, 160];
const STRIP_HEIGHT = 56;

function edTrims() {
  return editor.edits.trim || [];
}

function edTotal() {
  return (editor.data && editor.data.duration) || $("#ed-video").duration || 0;
}

// 62.35 → «1:02.35».
function edClock(sec) {
  const cs = Math.round(Math.max(0, sec || 0) * 100);
  const m = Math.floor(cs / 6000);
  const s = Math.floor(cs / 100) % 60;
  return `${m}:${String(s).padStart(2, "0")}.${String(cs % 100).padStart(2, "0")}`;
}

function edSetTrims(spans) {
  const sorted = spans.map(([a, b]) => [a, b]).sort((x, y) => x[0] - y[0]);
  const merged = [];
  for (const [a, b] of sorted) {
    const last = merged[merged.length - 1];
    if (last && a <= last[1] + 0.001) last[1] = Math.max(last[1], b);
    else merged.push([a, b]);
  }
  if (merged.length) editor.edits.trim = merged.map(([a, b]) => [Math.round(a * 1000) / 1000, Math.round(b * 1000) / 1000]);
  else delete editor.edits.trim;
}

// Пока плеер играет, вырезанное перескакивается: ролик звучит так, как соберётся.
function edSkipTrims(video) {
  if (video.paused) return;
  const t = video.currentTime;
  for (const [a, b] of edTrims()) {
    if (t >= a - 0.01 && t < b) {
      try { video.currentTime = b; } catch (_) { /* видео ещё не готово */ }
      return;
    }
  }
}

// Границы кусков: начало, конец, разрезы и края вырезанного.
function edBounds() {
  const total = edTotal();
  const out = [];
  const all = [0, total, ...editor.splits, ...edTrims().flat()].sort((a, b) => a - b);
  for (const t of all) {
    if (t < 0 || t > total + 1e-6) continue;
    if (!out.length || t - out[out.length - 1] > 0.02) out.push(Math.min(t, total));
  }
  return out;
}

function edPieces() {
  const bounds = edBounds();
  const trims = edTrims();
  const pieces = [];
  for (let k = 0; k + 1 < bounds.length; k += 1) {
    const a = bounds[k];
    const b = bounds[k + 1];
    const mid = (a + b) / 2;
    pieces.push({ a, b, cut: trims.some(([x, y]) => mid >= x && mid <= y) });
  }
  return pieces;
}

const samePiece = (p, q) => !!p && !!q && Math.abs(p.a - q.a) < 1e-3 && Math.abs(p.b - q.b) < 1e-3;

// Вернуть [a, b] из вырезанного: кусок снова в ролике.
function edUncut(a, b) {
  const out = [];
  for (const [x, y] of edTrims()) {
    if (y <= a + 1e-3 || x >= b - 1e-3) { out.push([x, y]); continue; }
    if (x < a - 1e-3) out.push([x, a]);
    if (y > b + 1e-3) out.push([b, y]);
  }
  return out.filter(([x, y]) => y - x >= TRIM_MIN);
}

function edPps() {
  return STRIP_ZOOM[Math.max(0, Math.min(STRIP_ZOOM.length - 1, editor.zoom))];
}

function edTrimToggle() {
  if (!editor.data) return;
  const video = $("#ed-video");
  if (!video.paused) video.pause();
  editor.trimMode = !editor.trimMode;
  editor.pick = null;
  renderEdTrim();
  renderEdLine();
  if (editor.trimMode) edStripFollow(video.currentTime || 0);
}

// Время под белой чертой.
function edStripTime() {
  const strip = $("#ed-strip");
  return Math.min(edTotal(), Math.max(0, (strip.scrollLeft || 0) / edPps()));
}

// Плеер → лента. Эту прокрутку обработчик ленты пальцем не считает.
function edStripFollow(t) {
  const strip = $("#ed-strip");
  if (!editor.trimMode || !strip || editor.stripTouch) return;
  editor.stripQuiet = Date.now() + 150;
  strip.scrollLeft = Math.max(0, t) * edPps();
  renderEdTrimFoot();
}

// Лента целиком: кадры, куски, разрезы. Перерисовывается на правку и смену
// масштаба; на каждый кадр плеера только едет прокрутка.
function renderEdStrip() {
  const strip = $("#ed-strip");
  const track = $("#ed-strip-track");
  const total = edTotal();
  const pps = edPps();
  const pad = Math.round(strip.clientWidth / 2);
  const width = Math.max(1, total * pps);
  track.style.width = `${width + 2 * pad}px`;
  const s = editor.data.strip;
  const cell = Math.max(16, Math.round(STRIP_HEIGHT * (s ? s.w / s.h : 9 / 16)));
  const frames = [];
  for (let x = 0; x < width; x += cell) {
    const style = [`left:${pad + x}px`, `width:${Math.min(cell, width - x)}px`];
    if (s && s.url) {
      // Кадр ячейки — тот, что под её левым краем; спрайт — сетка `cols` в ряд.
      const k = Math.min(s.count - 1, Math.floor(x / pps / s.step));
      const k2 = STRIP_HEIGHT / s.h;
      style.push(
        `background-image:url("${s.url}")`,
        `background-size:${(s.cols * s.w * k2).toFixed(1)}px auto`,
        `background-position:${(-(k % s.cols) * s.w * k2).toFixed(1)}px ${(-Math.floor(k / s.cols) * STRIP_HEIGHT).toFixed(1)}px`,
      );
    }
    frames.push(el("i", { class: "ed-strip__frame", style: style.join(";") }));
  }
  const pieces = edPieces().map((p) => el("i", {
    class: `ed-strip__piece${p.cut ? " is-cut" : ""}${samePiece(p, editor.pick) ? " is-picked" : ""}`,
    style: `left:${pad + p.a * pps}px;width:${Math.max(2, (p.b - p.a) * pps)}px`,
  }));
  const marks = edBounds().slice(1, -1).map((t) => el("i", { class: "ed-strip__split", style: `left:${pad + t * pps}px` }));
  track.replaceChildren(...frames, ...pieces, ...marks);
}

function renderEdTrimFoot() {
  if (!editor.trimMode) return;
  const pick = editor.pick;
  const del = $("#ed-trim-del");
  del.disabled = !pick;
  del.textContent = tr(pick && pick.cut ? "ed.trim_restore" : "ed.trim_delete");
  del.classList.toggle("is-restore", !!(pick && pick.cut));
  $("#ed-trim-len").textContent = pick
    ? tr(pick.cut ? "ed.trim_piece_cut" : "ed.trim_piece", { s: (pick.b - pick.a).toFixed(2), t: `${edClock(pick.a)}–${edClock(pick.b)}` })
    : edClock(edStripTime());
}

function renderEdTrim() {
  const panel = $("#ed-trim-panel");
  if (!panel) return;
  panel.hidden = !editor.trimMode;
  $("#ed-trim").classList.toggle("is-on", !!editor.trimMode);
  if (!editor.trimMode || !editor.data) return;
  // Выбранный кусок после правки или отмены: тот же, если ещё есть, — с новым
  // «вырезан ли», иначе выбор снимается.
  editor.pick = edPieces().find((p) => samePiece(p, editor.pick)) || null;
  const keep = edStripTime();
  renderEdStrip();
  editor.stripQuiet = Date.now() + 150;
  $("#ed-strip").scrollLeft = keep * edPps();
  renderEdTrimFoot();
}

function edTrimSplit() {
  const t = edStripTime();
  const total = edTotal();
  if (t < 0.05 || t > total - 0.05 || edBounds().some((b) => Math.abs(b - t) < TRIM_MIN)) {
    haptic("warning");
    toast(tr("ed.trim_edge"));
    return;
  }
  editor.splits = [...editor.splits, Math.round(t * 1000) / 1000].sort((a, b) => a - b);
  // Только что отрезанный кусок слева от черты — его чаще всего и удаляют.
  editor.pick = null;
  haptic();
  renderEdTrim();
  renderEdLine();
}

function edTrimDelete() {
  const pick = editor.pick;
  if (!pick) { toast(tr("ed.trim_pick")); return; }
  if (!pick.cut) {
    const left = edTotal() - edTrims().reduce((sum, [a, b]) => sum + (b - a), 0) - (pick.b - pick.a);
    if (left < 0.5) { haptic("warning"); toast(tr("ed.trim_all")); return; }
  }
  edCommit(() => edSetTrims(pick.cut ? edUncut(pick.a, pick.b) : [...edTrims(), [pick.a, pick.b]]));
}

function edTrimZoom(step) {
  const t = edStripTime();
  const next = Math.max(0, Math.min(STRIP_ZOOM.length - 1, editor.zoom + step));
  if (next === editor.zoom) return;
  editor.zoom = next;
  haptic();
  renderEdStrip();
  editor.stripQuiet = Date.now() + 150;
  $("#ed-strip").scrollLeft = t * edPps();
}

function edChoiceSheet(n, field, values, prefix) {
  const v = edScene(n);
  openSheet(tr(`ed.${field}`), values.map((value) =>
    el("button", {
      class: `option-row${v[field] === value ? " is-active" : ""}`, type: "button",
      onclick: () => { closeSheet(); edPatch(n, { [field]: value }); },
    }, [el("span", { text: tr(`${prefix}${value}`) }), v[field] === value ? icon("check", 18) : null])));
}

// Фото с телефона — десятки мегапикселей; серверу и ролику столько не нужно.
async function shrinkImage(file) {
  try {
    const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
    const k = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
    const canvas = el("canvas");
    canvas.width = Math.round(bitmap.width * k);
    canvas.height = Math.round(bitmap.height * k);
    canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close();
    const blob = await new Promise((done) => canvas.toBlob(done, "image/jpeg", 0.88));
    return blob || file;
  } catch (_) {
    return file; // браузер не разобрал — пусть попробует сервер
  }
}

async function uploadPicture(file) {
  const body = await shrinkImage(file);
  return api("/api/edit-media", { method: "POST", body, raw: true });
}

function edMediaSheet(n) {
  const data = editor.data;
  const thumbs = editor.photoThumbs;
  const limit = data.limits.photos;
  const hint = el("p", { class: "muted small" });
  const list = el("div", { class: "clips__list ed-photos" });
  const input = el("input", { type: "file", accept: "image/*", multiple: true, hidden: true });
  const pick = el("button", { class: "cta cta--slim", type: "button", onclick: () => input.click() }, [
    el("span", { class: "cta__title", "aria-live": "polite", text: tr("ed.upload") }),
  ]);
  const remove = el("button", {
    class: "btn-soft ed-remove", type: "button", text: tr("ed.remove_pic"), onclick: () => save([]),
  });
  const done = el("button", {
    class: "btn-soft ed-remove", type: "button", text: tr("ed.done"), onclick: closeSheet,
  });

  function save(keys) {
    edPatch(n, { media: keys.length ? { op: "set", keys } : { op: "remove" } });
    render();
  }

  function render() {
    const { photos, media, words } = edScene(n);
    remove.hidden = !media || !!photos.length;
    done.hidden = !photos.length;
    pick.hidden = photos.length >= limit || !words.length;
    hint.textContent = tr("ed.media_hint", { n: limit }) + (remove.hidden ? "" : " " + tr("ed.replace_pic"));
    list.replaceChildren(...photos.map((key, i) => {
      const number = { n: i + 1 };
      const thumb = el("span", { class: "clip__thumb" }, [icon("film", 20)]);
      // Только для уже собранной версии: новые миниатюры приходят с загрузкой.
      if (!thumbs.has(key)) {
        thumbs.set(key, api(`/api/edit-media?key=${encodeURIComponent(key)}`)
          .then((res) => res.thumb).catch(() => { thumbs.delete(key); }));
      }
      thumbs.get(key).then((url) => {
        if (!url) return;
        thumb.style.backgroundImage = `url(${url})`;
        thumb.classList.add("has-image");
      });
      function move(delta) {
        const keys = photos.slice();
        [keys[i], keys[i + delta]] = [keys[i + delta], keys[i]];
        save(keys);
      }
      return el("div", { class: "clip" }, [
        thumb,
        el("span", { class: "clip__text" }, [el("b", { text: tr("ed.photo", number) })]),
        el("button", {
          class: "clip__remove", type: "button", "aria-label": tr("ed.earlier", number),
          disabled: i === 0, onclick: () => move(-1),
        }, [icon("arrow", 18, "ed-earlier")]),
        el("button", {
          class: "clip__remove", type: "button", "aria-label": tr("ed.later", number),
          disabled: i === photos.length - 1, onclick: () => move(1),
        }, [icon("arrow", 18, "ed-later")]),
        el("button", {
          class: "clip__remove", type: "button", "aria-label": tr("ed.remove_photo", number),
          onclick: () => save(photos.filter((_, j) => i !== j)),
        }, [icon("close", 18)]),
      ]);
    }));
  }

  input.addEventListener("change", async () => {
    const files = Array.from(input.files || []);
    input.value = "";
    if (!files.length || pick.disabled) return;
    const keys = edScene(n).photos.slice();
    if (keys.length + files.length > limit) {
      popup(tr("err.title"), tr("ed.photo_limit", { n: limit }));
      return;
    }
    pick.disabled = remove.disabled = done.disabled = true;
    list.inert = true;
    const failed = [];
    let error = "";
    // По одному: сохраняем порядок выбора и не декодируем сразу несколько
    // больших фото на телефоне. Вся пачка отменяется одним нажатием.
    for (const [i, file] of files.entries()) {
      pick.firstChild.textContent = tr("ed.upload_progress", { n: i + 1, m: files.length });
      try {
        const got = await uploadPicture(file);
        keys.push(got.key);
        thumbs.set(got.key, Promise.resolve(got.thumb));
      } catch (e) {
        failed.push(file.name);
        error = e.message;
      }
      // Лист закрыли или открыли другой ролик, пока шёл запрос.
      if (!input.isConnected || data !== editor.data) return;
    }
    pick.disabled = remove.disabled = done.disabled = false;
    list.inert = false;
    pick.firstChild.textContent = tr("ed.upload");
    if (failed.length < files.length) save(keys);
    if (failed.length) popup(tr("err.title"), tr("ed.upload_error", { files: failed.join(", "), error }));
  });
  render();
  openSheet(tr("ed.media"), [hint, list, input, pick, remove, done]);
}

function editorMusicSource(d, edits) {
  if (edits.music === "off") return "off";
  if (edits.music_auto) return "auto";
  if (edits.music_upload || edits.music_track) return "own";
  return d.music && (!d.music.off || edits.music === "on") ? "current" : "off";
}

function clearEditorMusicSource(edits) {
  for (const key of ["music", "music_auto", "music_upload", "music_track"]) delete edits[key];
}

function edMusicSettings(d) {
  const tracks = d.music_catalog || [];
  if (!tracks.length && !d.music && !d.music_upload && !d.music_auto) return [];

  const current = tracks.find((track) => track.key === d.music?.track);
  const baseVolume = normalizedMusicVolume(d.music?.volume);
  let draftOwn = false;
  let busy = false;
  const modeButtons = ["off", "auto", "own"].map((mode) => el("button", {
    type: "button", text: tr(`music.${mode}`), "data-editor-music-mode": mode,
    onclick: () => selectMode(mode),
  }));
  if (d.music) modeButtons.unshift(el("button", {
    type: "button", text: tr("music.current"), "data-editor-music-mode": "current",
    onclick: () => selectMode("current"),
  }));
  const modes = el("div", { class: "seg seg--wide music__modes ed-music-modes", role: "group", "aria-label": tr("music.title") }, modeButtons);
  const fileInput = el("input", { type: "file", accept: "audio/*,.mp3,.m4a,.wav,.flac,.ogg,.opus,.aac", hidden: true });
  const uploadButton = el("button", {
    class: "btn-soft music__upload", type: "button", text: tr("music.upload"), onclick: () => fileInput.click(),
  });
  const linkInput = el("input", {
    class: "ed-input", type: "url", inputmode: "url", autocomplete: "off", autocapitalize: "off", spellcheck: "false",
    placeholder: tr("music.placeholder"), "aria-label": tr("music.placeholder"),
  });
  const rightsInput = el("input", { type: "checkbox" });
  const rights = el("label", { class: "music__rights" }, [rightsInput, el("span", { text: tr("music.rights") })]);
  const linkButton = el("button", { type: "button", class: "btn-soft music__upload", text: tr("music.check_link"), onclick: () => {
    if (!rightsInput.checked || !isDirectAudioUrl(linkInput.value.trim())) return;
    void loadTrack("music-link", { body: { url: linkInput.value.trim(), rights_confirmed: true } }, tr("music.custom_ready"));
  } });
  const picker = el("select", { id: "ed-music-track", class: "ed-input", "aria-label": tr("music.catalog") });
  const uploadStatus = el("p", { class: "music__hint", role: "status", "aria-live": "polite" });
  const own = el("div", { class: "music__own" }, [
    d.music_upload ? fileInput : null, d.music_upload ? uploadButton : null,
    d.music_upload ? el("p", { class: "music__hint", text: tr("music.link_hint") }) : null,
    d.music_upload ? linkInput : null, d.music_upload ? rights : null, d.music_upload ? linkButton : null,
    uploadStatus, picker,
  ].filter(Boolean));
  const player = el("audio", {
    class: "ed-music-preview", controls: true, preload: "metadata", "aria-label": tr("ed.music.preview"),
    onplay: () => $("#ed-video").pause(),
  });
  const playbackError = el("p", { class: "muted", role: "status", hidden: true, text: tr("ed.music.preview_error") });
  player.addEventListener("error", () => { playbackError.hidden = false; });
  const level = el("input", { type: "range", id: "ed-music-volume", min: "0", max: "100", step: "1", "aria-label": tr("ed.music.volume") });
  const value = el("output", { for: "ed-music-volume" });
  const volume = el("div", { class: "music__volume" }, [
    el("label", { for: "ed-music-volume" }, [el("span", { text: tr("ed.music.volume") }), value]), level,
  ]);

  function updateControls() {
    const source = editorMusicSource(d, editor.edits);
    const mode = draftOwn ? "own" : source;
    const { music_track: libraryKey, music_upload: uploadId } = editor.edits;
    for (const button of modeButtons) {
      const key = button.dataset.editorMusicMode;
      button.classList.toggle("is-active", key === mode);
      button.setAttribute("aria-pressed", String(key === mode));
      button.disabled = busy || (key === "auto" && !d.music_auto) || (key === "own" && !d.music_upload && !tracks.length);
    }
    own.hidden = mode !== "own";
    picker.hidden = !tracks.length && !editor.musicFiles.size;
    // A manually picked local catalog track remains available.
    picker.replaceChildren(el("option", { value: "", text: tr("music.catalog") }),
      ...tracks.map((track) => el("option", { value: track.key, text: track.title })),
      ...Array.from(editor.musicFiles, ([id, file]) => el("option", { value: `upload:${id}`, text: file.name })),
    );
    picker.value = uploadId ? `upload:${uploadId}` : libraryKey || "";
    picker.disabled = busy;
    uploadButton.disabled = busy;
    rightsInput.disabled = busy;
    linkInput.disabled = busy;
    linkButton.disabled = busy || !rightsInput.checked || !isDirectAudioUrl(linkInput.value.trim());
    uploadStatus.textContent = busy ? tr("music.checking") : draftOwn ? tr("music.need_track") : uploadId || libraryKey ? tr("music.custom_ready") : "";

    volume.hidden = source === "off" || draftOwn;
    const n = normalizedMusicVolume(editor.edits.music_volume ?? baseVolume);
    level.value = String(n);
    value.textContent = `${n}%`;
    level.disabled = busy;
    const url = draftOwn || source === "off" || source === "auto" ? null
      : uploadId ? editor.musicFiles.get(uploadId)?.url
      : libraryKey ? tracks.find((t) => t.key === libraryKey)?.url : current?.url || d.music?.upload_url;
    player.hidden = !url;
    if (url && player.getAttribute("src") !== url) {
      player.pause();
      playbackError.hidden = true;
      player.src = url;
    } else if (!url && player.hasAttribute("src")) {
      player.pause(); player.removeAttribute("src"); player.load(); playbackError.hidden = true;
    }
    try { player.volume = n / 100; } catch (_) {}
  }

  function selectMode(mode) {
    if (busy) return;
    if (mode === "own") {
      draftOwn = editorMusicSource(d, editor.edits) !== "own";
      updateControls();
      return;
    }
    draftOwn = false;
    edCommit(() => {
      clearEditorMusicSource(editor.edits);
      if (mode === "off") {
        if (d.music && !d.music.off) editor.edits.music = "off";
        delete editor.edits.music_volume;
      } else if (mode === "auto") {
        editor.edits.music_auto = true;
        editor.edits.music_volume = normalizedMusicVolume(editor.edits.music_volume ?? baseVolume);
      } else if (mode === "current") {
        if (d.music?.off) editor.edits.music = "on";
        if (editor.edits.music_volume === baseVolume) delete editor.edits.music_volume;
      }
    });
    updateControls();
  }

  function pickTrack(key) {
    if (!key) { draftOwn = true; updateControls(); return; }
    draftOwn = false;
    edCommit(() => {
      clearEditorMusicSource(editor.edits);
      if (key.startsWith("upload:")) editor.edits.music_upload = key.slice("upload:".length);
      else editor.edits.music_track = key;
      editor.edits.music_volume = normalizedMusicVolume(editor.edits.music_volume ?? baseVolume);
    });
    updateControls();
  }

  async function loadTrack(route, request, name) {
    if (busy || editor.busy) return;
    busy = true;
    updateControls();
    try {
      const saved = await api(`/api/jobs/${editor.jobId}/${route}`, { method: "POST", ...request });
      if (!own.isConnected || editor.data !== d || editor.busy) return;
      if (!saved.id) throw new Error(tr("music.need_track"));
      editor.musicFiles.set(saved.id, { name, url: saved.url });
      pickTrack(`upload:${saved.id}`);
    } catch (e) {
      if (own.isConnected && editor.data === d) popup(tr("err.title"), e.message);
    } finally {
      busy = false;
      if (own.isConnected && editor.data === d) updateControls();
    }
  }

  level.addEventListener("input", () => {
    const n = normalizedMusicVolume(Number(level.value));
    value.textContent = `${n}%`;
    try { player.volume = n / 100; } catch (_) {}
  });
  level.addEventListener("change", () => {
    const n = normalizedMusicVolume(Number(level.value));
    edCommit(() => {
      if (n === baseVolume && !editor.edits.music_auto && !editor.edits.music_track && !editor.edits.music_upload) delete editor.edits.music_volume;
      else editor.edits.music_volume = n;
    });
  });
  picker.addEventListener("change", () => pickTrack(picker.value));
  fileInput.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    fileInput.value = "";
    if (file) void loadTrack("music-upload", { body: file, raw: true }, file.name);
  });
  linkInput.addEventListener("input", () => { rightsInput.checked = false; updateControls(); });
  rightsInput.addEventListener("change", updateControls);
  updateControls();
  return [el("div", { class: "label", text: tr("ed.music.title") }), modes, own, player, playbackError, volume];
}

function edGeneralSheet() {
  const d = editor.data;
  if (!d) return;
  const parts = [];
  if (d.title !== null && d.title !== undefined) {
    const limit = (d.limits && d.limits.title) || 80;
    const input = el("input", { class: "ed-input", type: "text", maxlength: String(limit), enterkeyhint: "done" });
    input.value = editor.edits.title !== undefined ? editor.edits.title : d.title;
    input.addEventListener("change", () => {
      const text = input.value.trim().replace(/\s+/g, " ");
      edCommit(() => { if (text === d.title) delete editor.edits.title; else editor.edits.title = text; });
    });
    parts.push(el("div", { class: "label", text: tr("ed.title") }), input);
  }
  parts.push(...edMusicSettings(d));
  parts.push(el("div", { class: "label", text: tr("ed.grade") }));
  parts.push(...[true, false].map((on) => el("button", {
    class: `option-row${on === editor.grade ? " is-active" : ""}`, type: "button",
    onclick: () => { closeSheet(); edCommit(() => { editor.grade = on; }); },
  }, [el("span", { text: tr(on ? "ed.grade.on" : "ed.grade.off") }), on === editor.grade ? icon("check", 18) : null])));
  parts.push(el("div", { class: "label", text: tr("edit.color") }));
  parts.push(el("div", { class: "ed-words" }, state.boot.accents.map((a) =>
    el("button", {
      class: `swatch${a.key === editor.accent ? " is-active" : ""}`, type: "button",
      onclick: () => { closeSheet(); edCommit(() => { editor.accent = a.key; }); },
    }, [el("i", { class: "swatch__dot", style: `background:${a.color || "#F3D28F"}` }), el("span", { text: a.title })]))));
  parts.push(el("div", { class: "label", text: tr("edit.style") }));
  parts.push(...state.boot.presets.map((p) =>
    el("button", {
      class: `option-row${p.name === editor.preset ? " is-active" : ""}`, type: "button",
      onclick: () => { closeSheet(); edCommit(() => { editor.preset = p.name; }); },
    }, [el("span", { text: p.label || p.title }), p.name === editor.preset ? icon("check", 18) : null])));
  openSheet(tr("ed.general"), parts);
}

// Подтверждение — своим листом, а не окном Telegram: `showConfirm` на части
// клиентов молча не открывался, и «Собрать» не делала ничего (28.11.2026).
// Закрытый любым способом лист — это «нет».
let confirmDone = null;
function askConfirm(title, message, okLabel) {
  return new Promise((done) => {
    openSheet(title, [
      message ? el("p", { class: "confirm-text", text: message }) : null,
      el("button", {
        class: "cta cta--slim", type: "button",
        onclick: () => { confirmDone = null; closeSheet(); done(true); },
      }, [el("span", { class: "cta__title", text: okLabel })]),
      el("button", { class: "btn-soft ed-remove", type: "button", text: tr("ed.cancel"), onclick: () => closeSheet() }),
    ].filter(Boolean));
    confirmDone = done;
  });
}

async function edBuild() {
  const d = editor.data;
  if (!d || editor.busy) return;
  if (!edDirty()) { haptic("warning"); toast(tr("ed.nothing")); return; }
  const cost = d.cost || 0;
  // Не хватает токенов — в тарифы; правки остаются и ждут возвращения.
  if (cost > 0 && state.boot.user.balance < cost) {
    // Молча уводить в тарифы нельзя: человек нажал «Собрать» и не понял, почему ничего не собралось.
    haptic("warning");
    go("tariffs");
    popup(tr("ed.no_tokens_title"), tr("ed.no_tokens", { c: tokensText(cost), n: state.boot.user.balance }));
    return;
  }
  // Спрашиваем, только когда сборка стоит токенов: бесплатную подтверждать незачем.
  if (cost && !(await askConfirm(tr("ed.confirm_title"), tr("ed.confirm", { c: tokensText(cost) }), tr("ed.build")))) return;
  editor.busy = true;
  renderEdBuild();
  toast(tr("ed.sending"));
  try {
    const res = await api(`/api/jobs/${editor.jobId}/edit`, {
      method: "POST", body: { edits: editor.edits, preset: editor.preset, accent: editor.accent, grade: editor.grade },
    });
    haptic("success");
    editor.data = null; // правки ушли в сборку — выходим без вопроса «правки пропадут»
    await refreshBoot();
    state.jobs = [res.job, ...state.jobs.filter((j) => j.id !== res.job.id)];
    state.jobsLoaded = true;
    toast(tr("ed.started", { n: res.job.version }));
    go("videos", { replace: true });
  } catch (e) {
    haptic("error");
    if (e.status === 402) { await refreshBoot(); go("tariffs"); }
    popup(tr("err.title"), e.message);
  } finally {
    editor.busy = false;
    renderEdBuild();
  }
}

function initEditor() {
  const video = $("#ed-video");
  const player = $("#ed-player");
  const cards = $("#ed-cards");
  // На iPhone до нажатия «играть» приходят только метаданные: ждать первого
  // кадра значило бы крутить загрузку вечно.
  for (const ready of ["loadedmetadata", "loadeddata", "canplay", "error"]) {
    video.addEventListener(ready, () => player.classList.remove("is-loading"));
  }
  video.addEventListener("waiting", () => player.classList.add("is-loading"));
  video.addEventListener("playing", () => { player.classList.remove("is-loading"); player.classList.add("is-playing"); });
  video.addEventListener("pause", () => player.classList.remove("is-playing"));
  video.addEventListener("ended", () => player.classList.remove("is-playing"));
  // Перескок вырезанного: на каждом кадре, где браузер это умеет, иначе по
  // timeupdate (4 раза в секунду — короткий кусок может проскочить).
  let skipLoop = 0;
  video.addEventListener("playing", () => {
    if (!video.requestVideoFrameCallback) return;
    const id = ++skipLoop;
    const tick = () => {
      if (id !== skipLoop || video.paused || !editor.data) return;
      edSkipTrims(video);
      // Лента едет за плеером плавно, а не скачками `timeupdate`.
      if (editor.trimMode) edStripFollow(video.currentTime);
      video.requestVideoFrameCallback(tick);
    };
    video.requestVideoFrameCallback(tick);
  });
  video.addEventListener("timeupdate", () => {
    if (!editor.data) return;
    edSkipTrims(video);
    syncEdClock();
    if (video.paused) return;
    const n = edSceneAt(video.currentTime);
    if (n !== editor.current) edSetCurrent(n, { scroll: true });
  });
  $("#ed-play").addEventListener("click", () => {
    haptic();
    if (video.paused) video.play().catch(() => { /* автозапуск запрещён — нажмут ещё раз */ });
    else video.pause();
  });
  $("#ed-mute").addEventListener("click", () => {
    video.muted = !video.muted;
    player.classList.toggle("is-muted", video.muted);
    haptic();
  });
  // Шкала тянется пальцем, а не только тыкается: указатель захватывается, и
  // движение за пределы полоски не теряется. Пока тянут, кадр и время идут за
  // пальцем, а карточка встаёт на свою сцену, когда палец отпустили — лента,
  // прокручиваясь на каждом шаге, дёргала бы весь экран.
  const line = $("#ed-line");
  let dragging = false;
  let wasPlaying = false;
  const seekTo = (ev, final) => {
    const box = line.getBoundingClientRect();
    const share = Math.min(1, Math.max(0, (ev.clientX - box.left) / box.width));
    const time = share * (editor.data.duration || video.duration || 0);
    try {
      if (!final && video.fastSeek) video.fastSeek(time);
      else video.currentTime = time;
    } catch (_) { /* видео ещё не готово */ }
    const knob = $("#ed-knob");
    if (knob) knob.style.left = `${share * 100}%`;
    const n = edSceneAt(time);
    if (final || n !== editor.current) edSetCurrent(n, { scroll: final });
    if (editor.trimMode) edStripFollow(time);
    $("#ed-time").textContent = `${edTime(time)} / ${edTime(editor.data.duration || video.duration || 0)}`;
  };
  line.addEventListener("pointerdown", (ev) => {
    if (!editor.data || (ev.pointerType === "mouse" && ev.button !== 0)) return;
    dragging = true;
    wasPlaying = !video.paused;
    if (wasPlaying) video.pause();
    try { line.setPointerCapture(ev.pointerId); } catch (_) { /* старый WebView */ }
    line.classList.add("is-dragging");
    seekTo(ev, false);
    ev.preventDefault();
  });
  line.addEventListener("pointermove", (ev) => { if (dragging) seekTo(ev, false); });
  const release = (ev) => {
    if (!dragging) return;
    dragging = false;
    line.classList.remove("is-dragging");
    if (ev.type !== "pointercancel") seekTo(ev, true);
    if (wasPlaying) video.play().catch(() => { /* автозапуск запрещён */ });
    haptic();
  };
  line.addEventListener("pointerup", release);
  line.addEventListener("pointercancel", release);
  // Палец остановил ленту — текущей становится карточка по центру.
  let settle = null;
  cards.addEventListener("scroll", () => {
    clearTimeout(settle);
    settle = setTimeout(() => {
      if (!editor.data || Date.now() < editor.quietUntil) return;
      const mid = cards.scrollLeft + cards.clientWidth / 2;
      let best = 0;
      let gap = Infinity;
      for (const [n, card] of [...cards.children].entries()) {
        const d = Math.abs(card.offsetLeft + card.offsetWidth / 2 - mid);
        if (d < gap) { gap = d; best = n; }
      }
      if (best !== editor.current) { $("#ed-video").pause(); edSetCurrent(best, { seek: true }); }
    }, 140);
  }, { passive: true });
  $("#ed-undo").addEventListener("click", edUndo);
  $("#ed-redo").addEventListener("click", edRedo);
  $("#ed-general").addEventListener("click", () => { haptic(); edGeneralSheet(); });
  $("#ed-trim").addEventListener("click", () => { haptic(); edTrimToggle(); });
  $("#ed-trim-done").addEventListener("click", () => { haptic(); edTrimToggle(); });
  $("#ed-trim-split").addEventListener("click", edTrimSplit);
  $("#ed-trim-del").addEventListener("click", edTrimDelete);
  $("#ed-zoom-in").addEventListener("click", () => edTrimZoom(1));
  $("#ed-zoom-out").addEventListener("click", () => edTrimZoom(-1));
  // Лента: палец листает её, плеер встаёт на кадр под чертой. Прокрутку,
  // которую сделал сам плеер (`edStripFollow`), не считаем — иначе они гоняли
  // бы друг друга. Тап по ленте без прокрутки выбирает кусок.
  const strip = $("#ed-strip");
  let settleStrip = null;
  let frameAsked = false;
  strip.addEventListener("scroll", () => {
    if (!editor.trimMode || !editor.data || Date.now() < (editor.stripQuiet || 0)) return;
    editor.stripTouch = true;
    clearTimeout(settleStrip);
    settleStrip = setTimeout(() => {
      editor.stripTouch = false;
      try { video.currentTime = edStripTime(); } catch (_) { /* видео ещё не готово */ }
      syncEdClock();
    }, 160);
    if (!video.paused) video.pause();
    if (frameAsked) return;
    frameAsked = true;
    requestAnimationFrame(() => {
      frameAsked = false;
      const t = edStripTime();
      try {
        if (video.fastSeek) video.fastSeek(t);
        else video.currentTime = t;
      } catch (_) { /* видео ещё не готово */ }
      const total = edTotal();
      const knob = $("#ed-knob");
      if (knob && total) knob.style.left = `${(t / total) * 100}%`;
      $("#ed-time").textContent = `${edTime(t)} / ${edTime(total)}`;
      const n = edSceneAt(t);
      if (n !== editor.current) edSetCurrent(n);
      renderEdTrimFoot();
    });
  }, { passive: true });
  strip.addEventListener("click", (ev) => {
    if (!editor.trimMode || !editor.data) return;
    const box = $("#ed-strip-track").getBoundingClientRect();
    const pad = Math.round(strip.clientWidth / 2);
    const t = (ev.clientX - box.left - pad) / edPps();
    const piece = edPieces().find((p) => t >= p.a && t < p.b) || null;
    editor.pick = piece && !samePiece(piece, editor.pick) ? piece : null;
    haptic();
    renderEdTrim();
    renderEdLine();
  });
  $("#ed-build").addEventListener("click", edBuild);
}

// ------------------------------------------------------------------ «Обложка»

// Заказ обложки: ролик, стиль, надпись и кто на обложке. Рисует её сервер
// (`pipeline/cover.py`), сюда приходит только готовая картинка в «Результаты».
const cover = { jobId: null, style: null, text: "", typed: false, who: "graphic", format: "portrait", photoKey: null, all: false, order: null, busy: false };

function coverReels() {
  return state.jobs.filter((j) => !isCover(j) && j.status === "done");
}
function coverStyles() {
  const styles = (state.boot.cover && state.boot.cover.styles) || [];
  if (!cover.order) return styles;
  return cover.order.map((key) => styles.find((s) => s.key === key)).filter(Boolean);
}
function coverLimit() {
  return (state.boot.cover && state.boot.cover.max_text) || 80;
}

function coverPickReel(job) {
  cover.jobId = job.id;
  // Надпись по умолчанию — заголовок ролика; набранную человеком не трогаем.
  if (!cover.typed && cover.who === "video") cover.text = (job.title || "").slice(0, coverLimit());
}

function renderCover() {
  const reels = coverReels();
  const box = $("#cover-reels");
  $("#cover-reel-card").hidden = cover.who !== "video";
  $("#cover-format").replaceChildren(...[["portrait", "9:16"], ["square", "1:1"], ["landscape", "16:9"]].map(([value, label]) =>
    el("button", { type: "button", role: "radio", class: value === cover.format ? "is-active" : "",
      "aria-checked": value === cover.format ? "true" : "false", text: label,
      onclick: () => { cover.format = value; haptic(); renderCover(); } })));
  if (!state.jobsLoaded) {
    box.replaceChildren(el("div", { class: "skeleton skeleton--flat" }));
  } else if (!reels.length) {
    cover.jobId = null;
    box.replaceChildren(el("div", { class: "empty-line" }, [
      el("b", { text: tr("cover.need_reel") }), el("span", { class: "muted small", text: tr("cover.need_reel_sub") }),
    ]));
  } else {
    if (!reels.some((r) => r.id === cover.jobId)) coverPickReel(reels[0]);
    box.replaceChildren(...reels.map((r) =>
      el("button", {
        class: `cover-reel${r.id === cover.jobId ? " is-active" : ""}`, type: "button", role: "radio",
        "aria-checked": r.id === cover.jobId ? "true" : "false", "aria-label": `${jobTitle(r)} · ${jobSub(r)}`,
        onclick: () => { if (cover.jobId !== r.id) { coverPickReel(r); haptic(); renderCover(); } },
      }, [jobThumb(r)])));
  }

  const styles = coverStyles();
  if (!styles.some((s) => s.key === cover.style)) cover.style = styles.length ? styles[0].key : null;
  const shown = cover.all ? styles : styles.slice(0, 6);
  // Выбранный стиль виден всегда: в свёрнутой сетке он занимает последнее место.
  const chosen = styles.find((s) => s.key === cover.style);
  if (chosen && !shown.includes(chosen)) shown[shown.length - 1] = chosen;
  $("#cover-grid").replaceChildren(...shown.map((s) =>
    el("button", {
      class: `cover-style${s.key === cover.style ? " is-active" : ""}`, type: "button", role: "radio",
      "aria-checked": s.key === cover.style ? "true" : "false", "aria-label": s.title, title: s.title,
      onclick: () => { cover.style = s.key; haptic(); renderCover(); },
    }, [el("img", { src: s.preview, alt: "", loading: "lazy" }), el("i", { class: "cover-style__check" }, [icon("check", 14)])])));
  const more = $("#cover-all");
  more.hidden = styles.length <= 6;
  more.replaceChildren(tr(cover.all ? "cover.less" : "cover.all"), icon(cover.all ? "down" : "chevron", 16));

  const input = $("#cover-text");
  input.maxLength = coverLimit();
  if (input.value !== cover.text) input.value = cover.text;
  $("#cover-count").textContent = `${cover.text.length} / ${coverLimit()}`;
  $("#cover-clear").hidden = !cover.text;

  $("#cover-who").replaceChildren(...[["video", "cover.from_video"], ["photo", "cover.from_photo"], ["graphic", "cover.graphic"]].map(([value, key]) =>
    el("button", {
      type: "button", role: "radio", class: value === cover.who ? "is-active" : "",
      "aria-checked": value === cover.who ? "true" : "false", text: tr(key),
      onclick: () => { if (cover.who !== value) { cover.who = value; if (value === "video" && !cover.typed) { const reel = coverReels().find((r) => r.id === cover.jobId); if (reel) coverPickReel(reel); } haptic(); renderCover(); } },
    })));
  $("#cover-who-hint").textContent = tr(cover.who === "video" ? "cover.video_hint" : cover.who === "photo" ? "cover.photo_hint" : "cover.graphic_hint");
  const photo = $("#cover-photo");
  photo.hidden = cover.who !== "photo";
  if (!photo.disabled) photo.textContent = tr(cover.photoKey ? "cover.photo_done" : "cover.photo_pick");
  renderCoverCta();
}

function coverCost() {
  return (state.boot.cover && state.boot.cover.cost) || 0;
}

function renderCoverCta() {
  const u = state.boot.user;
  const btn = $("#cover-go");
  const cost = coverCost();
  const short = cost > 0 && u.balance < cost;
  const ready = cover.who === "video" ? !!cover.jobId : cover.who === "photo" ? !!cover.photoKey : !!cover.text.trim();
  btn.disabled = cover.busy;
  btn.classList.toggle("is-idle", !ready && !short);
  $("#cover-go-title").textContent = tr(short ? "cta.topup" : "cover.go");
  $("#cover-go-sub").textContent = short
    ? tr("cover.missing", { n: tokensText(cost - u.balance) })
    : (cover.who === "video" && !cover.jobId ? tr("cover.need_reel")
      : (!ready ? tr(cover.who === "graphic" ? "cover.need_text" : "cover.need_photo")
        : (cost ? tr("cover.charge", { c: tokensText(cost), n: u.balance }) : tr("cover.free"))));
}

async function coverSubmit() {
  if (cover.busy) return;
  const cost = coverCost();
  if (cost > 0 && state.boot.user.balance < cost) { go("tariffs"); return; }
  if (cover.who === "video" && !cover.jobId) { haptic("warning"); go("studio"); return; }
  if (cover.who === "graphic" && !cover.text.trim()) { haptic("warning"); $("#cover-text").focus(); return; }
  if (cover.who === "photo" && !cover.photoKey) { haptic("warning"); $("#cover-photo-input").click(); return; }
  cover.busy = true;
  renderCoverCta();
  try {
    const res = await api("/api/covers", {
      method: "POST",
      body: { job_id: cover.who === "video" ? cover.jobId : null, source: cover.who, format: cover.format, style: cover.style, text: cover.text, photo_key: cover.who === "photo" ? cover.photoKey : null },
    });
    haptic("success");
    await refreshBoot();
    state.jobs = [res.job, ...state.jobs.filter((j) => j.id !== res.job.id)];
    state.jobsLoaded = true;
    state.jobsFilter = "covers";
    toast(tr("cover.started"));
    go("videos", { replace: true });
  } catch (e) {
    haptic("error");
    if (e.status === 402) { await refreshBoot(); go("tariffs"); }
    popup(tr("err.title"), e.message);
  } finally {
    cover.busy = false;
    renderCoverCta();
  }
}

function initCover() {
  const input = $("#cover-text");
  input.addEventListener("input", () => {
    cover.text = input.value.slice(0, coverLimit());
    cover.typed = true;
    $("#cover-count").textContent = `${cover.text.length} / ${coverLimit()}`;
    $("#cover-clear").hidden = !cover.text;
    renderCoverCta();
  });
  input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") input.blur(); });
  $("#cover-clear").addEventListener("click", () => { cover.text = ""; cover.typed = true; haptic(); renderCover(); input.focus(); });
  $("#cover-shuffle").addEventListener("click", () => {
    const keys = ((state.boot.cover && state.boot.cover.styles) || []).map((s) => s.key);
    for (let i = keys.length - 1; i > 0; i -= 1) {
      const k = Math.floor(Math.random() * (i + 1));
      [keys[i], keys[k]] = [keys[k], keys[i]];
    }
    cover.order = keys;
    haptic();
    renderCover();
  });
  $("#cover-all").addEventListener("click", () => { cover.all = !cover.all; haptic(); renderCover(); });
  const photo = $("#cover-photo");
  const file = $("#cover-photo-input");
  photo.addEventListener("click", () => { if (!photo.disabled) file.click(); });
  file.addEventListener("change", async () => {
    const picked = file.files && file.files[0];
    file.value = "";
    if (!picked) return;
    photo.disabled = true;
    photo.textContent = tr("ed.uploading");
    try {
      cover.photoKey = (await uploadPicture(picked)).key;
      haptic("success");
    } catch (e) {
      popup(tr("err.title"), e.message);
    } finally {
      photo.disabled = false;
      renderCover();
    }
  });
  $("#cover-go").addEventListener("click", coverSubmit);
}

// ------------------------------------------------------------------ лист снизу

let sheetReturnFocus = null;
function openSheet(title, body) {
  sheetReturnFocus = document.activeElement;
  $("#sheet-title").textContent = title;
  $("#sheet-body").replaceChildren(...[].concat(body));
  $("#sheet").hidden = false;
  syncBackButton();
  const close = $("#sheet [data-sheet-close].icon-btn");
  if (close) close.focus();
}
function closeSheet() {
  if ($("#sheet").hidden) return false;
  $("#sheet").hidden = true;
  if (confirmDone) { const done = confirmDone; confirmDone = null; done(false); }
  // Содержимое убираем: плеер в закрытом листе продолжал бы играть.
  $("#sheet-body audio")?.pause();
  $("#sheet-body").replaceChildren();
  syncBackButton();
  if (sheetReturnFocus && sheetReturnFocus.focus) sheetReturnFocus.focus();
  return true;
}

async function openHistory() {
  haptic();
  openSheet(tr("history.title"), el("div", { class: "skeleton" }));
  let items;
  try {
    items = (await api("/api/payments")).items;
  } catch (e) {
    $("#sheet-body").replaceChildren(el("p", { class: "muted", text: e.message }));
    return;
  }
  if (!items.length) {
    $("#sheet-body").replaceChildren(el("p", { class: "muted empty-line", text: tr("history.empty") }));
    return;
  }
  $("#sheet-body").replaceChildren(...items.map((it) => {
    const bonus = it.kind === "bonus";
    return el("div", { class: "history-row" }, [
      el("span", { class: "tile" }, [icon(bonus ? "invite" : "star", 18, bonus ? null : "star")]),
      el("span", { class: "list-row__text" }, [
        el("b", { text: tr(bonus ? (it.second ? "history.bonus2" : "history.bonus") : "history.payment") }),
        el("span", { class: "muted", text: fmtWhen(it.at) }),
      ]),
      el("span", { class: "list-row__end" }, [
        el("b", { class: "pos", text: bonus ? `+${fmtShare(it.share)}` : `+${it.tokens}` }),
        el("span", { class: "muted", text: bonus ? tokensWord(it.share % 100 ? 2 : it.share / 100) : (it.stars ? `${it.stars} ⭐` : `${fmtRub(it.rub || 0)} ₽`) }),
      ]),
    ]);
  }));
}

// ------------------------------------------------------------------ «Приглашения»

function referralLink() {
  const r = state.boot.referral;
  return r ? `https://t.me/${state.boot.bot_username}?start=${r.code}` : "";
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    // WebView Telegram на части клиентов не пускает в буфер обмена через
    // Clipboard API — старый путь через выделение работает почти везде.
    const area = el("textarea", { style: "position:fixed;opacity:0" });
    area.value = text;
    document.body.append(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
    area.remove();
    return ok;
  }
}

function shareInvite() {
  const share = `https://t.me/share/url?url=${encodeURIComponent(referralLink())}&text=${encodeURIComponent(tr("invite.text"))}`;
  haptic();
  openTelegram(share);
}

// Партнёр получает за приглашённых деньги, а не токены: страница та же,
// суммы на ней — в рублях.
const isPartner = () => !!(state.boot.referral && state.boot.referral.partner);
// Второй круг: с оплат тех, кого привели ваши приглашённые, — ещё `second` %.
// Фраза для вставки в тексты; ноль — второго круга нет, и фразы тоже.
const secondPercent = () => (state.boot.referral && state.boot.referral.second) || 0;
const secondRule = () => (secondPercent() > 0 ? tr("invite.second", { p: secondPercent() }) : "");

function renderInviteStatic() {
  const r = state.boot.referral;
  if (!r) return;
  const p = r.percent;
  const partner = isPartner();
  $("#invite-lead").textContent = tr(partner ? "invite.lead_partner" : "invite.lead", { p, s: secondRule() });
  $("#invite-link").textContent = referralLink();
  const credit = $("#ref-credit");
  credit.hidden = partner || !(r.credit > 0);
  credit.textContent = tr("invite.credit", { n: fmtShare(r.credit) });
  $("#ref-earned-label").textContent = tr(partner ? "partner.earned" : "invite.earned");
  $(".stats3").classList.toggle("is-money", partner);
  $("#ref-period-text").textContent = tr(`period.${state.refDays}`);
  $("#partner-title").textContent = tr(partner ? "partner.you" : "partner.title");
  $("#partner-sub").textContent = tr(partner ? "partner.you_sub" : "partner.sub", { p });
  $("#partner-go").hidden = partner;
  $("#payout-badge").textContent = tr(partner ? "partner.earned" : "partner.payout");
  // У партнёра сумма — с обоих кругов, и подпись называет оба процента.
  const foot = partner ? (secondPercent() > 0 ? "partner.earned_foot2" : "partner.earned_foot") : "partner.payout_foot";
  $("#payout-foot").textContent = tr(foot, { p, s: secondPercent() });
  // До статуса — пример выплаты, после — настоящий заработок за всё время.
  const earned = state.refs ? state.refs.stats.earned_kopecks : 0;
  $("#payout-sum").textContent = partner ? `+${fmtMoney(earned)}` : `+${fmtRub(4500)}\u00a0₽`;
  fitInvite();
}

// Период списка приглашённых — выбор из трёх в листе снизу.
function openPeriod() {
  haptic();
  openSheet(tr("period.title"), [7, 30, 0].map((d) =>
    el("button", {
      class: `option-row${d === state.refDays ? " is-active" : ""}`, type: "button",
      onclick: () => {
        closeSheet();
        if (state.refDays === d) return;
        state.refDays = d;
        haptic();
        renderInviteStatic();
        loadReferrals();
      },
    }, [el("span", { text: tr(`period.${d}`) }), d === state.refDays ? icon("check", 18) : null])));
}

// «Стать партнёром»: статус включается сразу, и страница тут же переходит на
// деньги (просьба владельца 14.12.2026). Автовывода нет — только показ.
let partnerBusy = false;
async function becomePartner() {
  if (partnerBusy || isPartner()) return;
  partnerBusy = true;
  haptic();
  try {
    await api("/api/partner", { method: "POST" });
    state.boot.referral.partner = true;
    haptic("success");
    toast(tr("partner.done"));
    renderUser();
    renderInviteStatic();
    renderReferrals();
  } catch (e) {
    haptic("error");
    toast(e.message);
  } finally {
    partnerBusy = false;
  }
}
function partnerTerms() {
  haptic();
  const p = state.boot.referral ? state.boot.referral.percent : 0;
  popup(tr(isPartner() ? "partner.you" : "partner.title"),
    tr(isPartner() ? "partner.you_terms" : "partner.terms_text", { p, s: secondRule() }));
}

function renderReferrals() {
  const data = state.refs;
  if (!data) {
    $("#ref-friends").replaceChildren(el("div", { class: "skeleton" }));
    return;
  }
  const s = data.stats;
  const partner = isPartner();
  // Партнёру — деньги; токены, набежавшие до статуса, уже на балансе.
  const amount = partner ? fmtMoney : fmtShare;
  $("#ref-invited").textContent = s.invited;
  $("#ref-paid").textContent = s.paid;
  $("#ref-earned").textContent = `+${amount(partner ? s.earned_kopecks : s.earned)}`;
  $("#ref-invited-today").textContent = tr("invite.today", { n: s.invited_today });
  $("#ref-paid-today").textContent = tr("invite.today", { n: s.paid_today });
  $("#ref-earned-today").textContent = tr("invite.today", { n: amount(partner ? s.earned_kopecks_today : s.earned_today) });
  if (partner) $("#payout-sum").textContent = `+${fmtMoney(s.earned_kopecks)}`;
  fitInvite();
  // Друзья друзей — отдельной строкой: их заработок уже входит в «Заработано».
  const second = $("#ref-second");
  second.hidden = !(secondPercent() > 0 && s.second_invited > 0);
  if (!second.hidden) {
    const tokens = `+${shareText(s.second_earned)}`;
    second.replaceChildren(
      `${tr("invite.second_title", { p: secondPercent() })} `,
      ...countLine(s.second_invited, s.second_paid, partner && (s.second_earned_kopecks || !s.second_earned)
        ? `+${fmtMoney(s.second_earned_kopecks)}` : tokens),
    );
  }

  const friends = data.friends;
  const paid = friends.filter((f) => f.paid).length;
  const earnedOf = (f) => (partner ? f.earned_kopecks : f.earned);
  // Друг, оплативший до партнёрства, принёс токены, а не деньги: показываем их,
  // а не «+0 ₽», будто оплата ничего не дала.
  const friendEarned = (f) => (partner && !f.earned_kopecks && f.earned
    ? `+${shareText(f.earned)}`
    : `+${amount(earnedOf(f))}`);
  // Сводка — по всем приглашённым за период, с сервера: список ограничен
  // последними, и по нему одному у блогера выходило «50 пришли» при 60.
  const sum = data.summary || {
    came: friends.length, paid,
    earned: friends.reduce((x, f) => x + f.earned, 0),
    earned_kopecks: friends.reduce((x, f) => x + f.earned_kopecks, 0),
  };
  $("#ref-summary").replaceChildren(...countLine(sum.came, sum.paid,
    partner ? `+${fmtMoney(sum.earned_kopecks)}` : `+${shareText(sum.earned)}`));
  if (!friends.length) {
    $("#ref-friends").replaceChildren(el("p", {
      class: "muted friends-empty", text: tr(state.refDays ? "invite.none_period" : "invite.none_all"),
    }));
    return;
  }
  const rows = friends.map((f) => {
    const name = f.name || tr("invite.noname");
    return el("div", { class: "list-row" }, [
      el("span", { class: "avatar", text: initial(name) }),
      el("span", { class: "list-row__text" }, [el("b", { text: name }), el("span", { class: "muted", text: fmtDate(f.joined_at) })]),
      el("span", { class: "list-row__end" }, f.paid
        ? [el("b", { class: "pos", text: friendEarned(f) }), el("span", { class: "muted", text: tr("invite.friend_paid") })]
        : [el("span", { class: "muted", text: tr("invite.friend_waiting") })]),
    ]);
  });
  if (friends.length < sum.came) {
    rows.push(el("p", { class: "muted small friends-more", text: tr("invite.shown", { n: friends.length, total: sum.came }) }));
  }
  $("#ref-friends").replaceChildren(...rows);
}

// «3 пришли · 1 оплатил · +72 токена»: число не отрывается от слова, строка не
// начинается с «·», глагол согласован с числом («1 пришёл», «2 пришли»).
function countLine(came, paid, amount) {
  const pair = (n, key) => el("span", { class: "nowrap" }, [
    el("b", { text: String(n) }), `\u00a0${plural(n, tr(`${key}_one`), tr(key), tr(key))}`,
  ]);
  return [pair(came, "invite.sum_came"), "\u00a0· ", pair(paid, "invite.sum_paid"), "\u00a0· ",
    el("b", { class: "pos nowrap", text: amount })];
}

// Сумма партнёра («+12 345,60 ₽») шире числа токенов: шрифт уменьшается, пока
// она не влезет в свою колонку. Скрытый экран не меряется — его подгонят при показе.
function fitStat(node, min) {
  node.style.fontSize = "";
  if (!node.clientWidth) return;
  let size = parseFloat(getComputedStyle(node).fontSize);
  // Ширина текста — дробная: scrollWidth округляет её до clientWidth, и лишние
  // полпикселя уходили в многоточие («+16 006,90…» без ₽).
  const range = document.createRange();
  range.selectNodeContents(node);
  while (range.getBoundingClientRect().width > node.clientWidth && size > min) {
    size -= 1;
    node.style.fontSize = `${size}px`;
  }
}
function fitInvite() {
  fitStat($("#ref-earned"), 12);
  fitStat($("#payout-sum"), 9);
}

async function loadReferrals() {
  if (!state.boot.referral) return;
  const days = state.refDays;
  try {
    const data = await api(`/api/referrals?days=${days}&tz=${new Date().getTimezoneOffset()}`);
    if (days !== state.refDays) return; // пока шёл ответ, выбрали другой период
    state.refs = data;
    renderReferrals();
  } catch (e) {
    if (state.screen === "invite") toast(e.message);
  }
}

// ------------------------------------------------------------------ «Профиль» и общее

function renderUser() {
  const u = state.boot.user;
  const name = u.first_name || u.username || tr("profile.noname");
  for (const n of $$("[data-user-name]")) n.textContent = name;
  for (const n of $$("[data-user-handle]")) n.textContent = u.username ? `@${u.username}` : "";
  // Фото из Telegram, а без него — первая буква имени.
  const me = tg && tg.initDataUnsafe && tg.initDataUnsafe.user;
  const photo = me && /^https:\/\//.test(me.photo_url || "") ? me.photo_url : "";
  for (const n of $$("[data-avatar]")) {
    n.textContent = photo ? "" : initial(name);
    n.classList.toggle("has-photo", !!photo);
    n.style.backgroundImage = photo ? `url("${encodeURI(photo)}")` : "";
  }
  for (const brand of $$("[data-brand]")) {
    brand.replaceChildren(
      state.boot.bot_name || "Reels",
      el("i", { class: "grad-dot", text: "▶" }),
      el("span", { class: "logo__santa-hat ny-only", "aria-hidden": "true" }),
    );
  }
  for (const n of $$("[data-needs='referral']")) n.hidden = !state.boot.referral;
  const p = state.boot.referral ? state.boot.referral.percent : 0;
  const partner = isPartner();
  $("#profile-invite-sub").textContent = tr(partner ? "profile.invite_sub_partner" : "profile.invite_sub", { p });
  $("#home-invite-sub").textContent = tr(partner ? "home.invite_sub_partner" : "home.invite_sub");
  $("#home-invite-bonus").textContent = tr(partner ? "home.invite_bonus_partner" : "home.invite_bonus", { p });
}

function renderProfile() {
  const u = state.boot.user;
  const links = state.boot.links || {};
  $("#profile-topup").hidden = u.is_admin;
  const hint = $("#profile-hint");
  hint.hidden = !u.is_admin;
  hint.textContent = u.is_admin ? tr("profile.hint_admin") : "";
  // Канал и оферта — только с адресом: строка в никуда хуже отсутствующей.
  $("#open-channel").hidden = !links.channel;
  $("#open-offer").hidden = !links.offer;
  $("#open-privacy").hidden = !links.privacy;
}

function renderBalance() {
  const u = state.boot.user;
  const n = u.balance;
  // Разряды, как у цен: «999 954», а не «999954».
  const shown = Number(n).toLocaleString(locale());
  for (const node of $$("[data-balance-value]")) node.textContent = u.is_admin ? "∞" : shown;
  for (const node of $$("[data-balance-unit]")) node.textContent = u.is_admin ? tr("balance.unlimited") : tokensWord(n);
  for (const node of $$("[data-balance-count]")) node.textContent = u.is_admin ? "∞" : shown;
  $("#balance-note").textContent = tr(
    u.is_admin ? "balance.note_admin" : "balance.note",
    { c: tokensText(videoCost()) },
  );
  renderCta();
  if (state.screen === "cover") renderCoverCta();
}

function renderLanguages() {
  const current = currentLang();
  for (const box of $$("[data-lang-seg]")) {
    box.replaceChildren(...["ru", "en"].map((code) =>
      el("button", {
        type: "button", class: code === current ? "is-active" : "", text: code.toUpperCase(),
        "aria-pressed": code === current ? "true" : "false",
        onclick: () => setLanguage(code),
      })));
  }
}

async function setLanguage(code) {
  if (code === currentLang()) return;
  haptic();
  const previous = state.boot.user.lang;
  state.boot.user.lang = code;
  rerenderAll();
  try {
    await api("/api/language", { method: "POST", body: { lang: code } });
    // Названия цветов и стадий приходят с сервера на языке пользователя —
    // перечитываем.
    const fresh = await api("/api/bootstrap");
    state.boot.accents = fresh.accents;
    state.boot.user = fresh.user;
    rerenderAll();
    loadJobs();
  } catch (e) {
    state.boot.user.lang = previous;
    rerenderAll();
    popup(tr("err.title"), e.message);
  }
}

function rerenderAll() {
  applyStaticTexts();
  sidebarTitles();
  renderUser();
  renderLanguages();
  renderThemeSeg();
  renderPresets();
  renderAccents();
  renderOptions();
  renderLimits();
  renderNext();
  renderBalance();
  renderHeader();
  preview.render();
  if (state.file) setFile(state.file);
  if (state.topFile) setFile(state.topFile, "top");
  renderScreen(state.screen);
}

// ------------------------------------------------------------------ навигация

const TITLES = { home: "nav.home", invite: "title.invite", studio: "nav.studio", edit: "nav.edit", editor: "nav.editor", cover: "cover.title", videos: "nav.videos", tariffs: "nav.tariffs", profile: "nav.profile" };

const isRoot = () => ROOT_SCREENS.includes(state.screen);

function renderHeader() {
  // Вкладка: логотип, уведомления, баланс. Вложенный экран: «назад»,
  // название (у монтажа ещё шаг) и баланс.
  const root = isRoot();
  document.documentElement.classList.toggle("is-sub", !root);
  // Редактор сцен занимает весь экран: вместо баланса «Собрать», нижней панели нет.
  const editing = state.screen === "editor";
  document.documentElement.classList.toggle("is-editor", editing);
  $(".balance-pill").hidden = editing;
  $("#ed-build").hidden = !editing;
  $("#topbar-title").hidden = root;
  for (const n of $$("[data-root-only]")) n.hidden = !root;
  $("#page-title").textContent = tr(TITLES[state.screen] || "nav.home");
  const step = $("#page-step");
  step.hidden = state.screen !== "edit";
  step.textContent = tr("step", { n: state.step });
  document.title = `${tr(TITLES[state.screen] || "nav.home")} · ${(state.boot && state.boot.bot_name) || "Reels"}`;
}

function canGoBack() {
  return !$("#sheet").hidden || !isRoot() || state.history.length > 0;
}

function goBack() {
  if (closeSheet()) return;
  if (state.screen === "edit" && state.step === 2) { setStep(1); return; }
  if (state.screen === "editor" && edDirty()) {
    // Правки живут только здесь: уйти — значит их потерять, спрашиваем.
    askConfirm(tr("ed.leave_title"), tr("ed.leave"), tr("ed.leave_ok")).then((ok) => { if (ok) { editor.data = null; goBack(); } });
    return;
  }
  const prev = state.history.pop();
  // Вложенный экран открыли сразу (кнопкой из чата) — возвращаемся туда,
  // откуда в него попадают: монтаж из «Студии», редактор из «Результатов».
  const home = { edit: "studio", editor: "videos" }[state.screen] || "home";
  go(prev || home, { push: false });
}

// Две кнопки «назад» — Telegram и своя в шапке — живут от одного условия:
// иначе открытый лист «Истории» закрывался одной и не закрывался другой.
function syncBackButton() {
  // Своя «назад» — только на вложенных экранах: на вкладках её место занято
  // логотипом, там возврат делает кнопка Telegram.
  $("#back").hidden = isRoot();
  if (!tg || !tg.BackButton) return;
  if (canGoBack()) tg.BackButton.show(); else tg.BackButton.hide();
}

function renderScreen(screen) {
  if (screen === "home") renderHome();
  if (screen === "studio") renderStudio();
  if (screen === "videos") renderJobs();
  if (screen === "editor") renderEditor();
  if (screen === "cover") renderCover();
  if (screen === "tariffs") renderTariffs();
  if (screen === "profile") renderProfile();
  if (screen === "invite") { renderInviteStatic(); renderReferrals(); }
}

function go(screen, { push = true, replace = false } = {}) {
  screen = SCREEN_ALIASES[screen] || screen;
  if (!SCREENS.includes(screen)) screen = "home";
  if (screen === "invite" && !state.boot.referral) { shareInvite(); return; }
  // Редактор открывают на конкретном ролике; без него показывать нечего.
  if (screen === "editor" && !editor.jobId) screen = "videos";
  closeSheet();
  const entered = screen !== state.screen;
  if (entered && state.screen === "editor") edStop();
  if (screen !== state.screen) {
    // Главная — корень: дойдя до неё, историю дальше не копим, иначе «назад»
    // водил бы кругами по всем когда-то открытым вкладкам.
    if (screen === "home") state.history = [];
    else if (push && !replace && state.screen) state.history.push(state.screen);
    state.screen = screen;
  }
  for (const s of $$("[data-screen]")) s.hidden = s.dataset.screen !== screen;
  for (const b of $$("[data-nav]")) b.classList.toggle("is-active", b.dataset.nav === (NAV_OF[screen] || screen));
  syncDesignMode();
  window.scrollTo({ top: 0 });
  renderHeader();
  syncBackButton();
  syncPreview();
  renderScreen(screen);
  if (["videos", "home", "studio", "cover"].includes(screen)) loadJobs();
  if (screen === "invite") loadReferrals();
  if (screen === "editor") {
    // Тот же ролик (вернулись из тарифов) — правки на месте; другой — грузим заново.
    if (!editor.data || editor.data.job.id !== editor.jobId) loadEditor();
    else if (entered) {
      // Возврат из тарифов: та же сцена и тот же кадр. Лента была скрыта и
      // забыла прокрутку, а её обработчик выбрал бы по нулевой прокрутке
      // другую карточку — сцена «уезжала» на одну-две вперёд.
      editor.quietUntil = Date.now() + 1200;
      const scene = editor.data.scenes[editor.current];
      edAttachVideo(scene ? scene.start + 0.02 : 0.1);
      renderEditor();
    }
  }
  if (screen === "edit" && state.step === 2) setStep(2);
}

async function refreshBoot() {
  const fresh = await api("/api/bootstrap");
  const wasUnlocked = !!state.boot.user.clean_export_unlocked;
  state.boot.user = fresh.user;
  state.boot.packages = fresh.packages;
  state.boot.referral = fresh.referral;
  state.boot.links = fresh.links;
  renderBalance();
  renderUser();
  if (!wasUnlocked && fresh.user.clean_export_unlocked) {
    const wanted = state.trialTarget;
    await loadJobs();
    if (wanted && state.screen === "tariffs") {
      const original = state.jobs.find((j) => j.id === wanted && playable(j) && !j.watermarked);
      if (original) {
        state.trialTarget = null;
        try { localStorage.removeItem(trialTargetKey()); } catch (_) {}
        go("videos");
        toast(tr("trial.unlocked"));
        openPlayer(original);
      }
    }
  }
}

const COLLAPSE_KEY = "reel-sidebar";
function initSidebar() {
  const shell = $("#app");
  let saved = null;
  try { saved = localStorage.getItem(COLLAPSE_KEY); } catch (_) { /* приватный режим */ }
  shell.classList.toggle("is-collapsed", saved === "1");
  $("#collapse").addEventListener("click", () => {
    const next = !shell.classList.contains("is-collapsed");
    shell.classList.toggle("is-collapsed", next);
    try { localStorage.setItem(COLLAPSE_KEY, next ? "1" : "0"); } catch (_) { /* не критично */ }
    haptic();
  });
  sidebarTitles();
}

// В свёрнутой панели подписи спрятаны — пусть живут во всплывающей подсказке.
// Отдельно, потому что язык меняется на ходу, и подсказки должны идти за ним.
function sidebarTitles() {
  for (const b of $$(".side-nav__item")) {
    const label = b.querySelector("[data-i18n]");
    if (label) b.title = label.textContent;
  }
}

async function main() {
  initTheme();
  initSeason();
  applyStaticTexts();
  if (!tg || !tg.initData) {
    $("#blocker").hidden = false;
    return;
  }
  tg.ready();
  tg.expand();
  try { tg.disableVerticalSwipes && tg.disableVerticalSwipes(); } catch (_) { /* старый клиент */ }
  if (tg.BackButton) tg.BackButton.onClick(goBack);

  try {
    state.boot = await api("/api/bootstrap");
  } catch (e) {
    $("#blocker").hidden = false;
    $("#blocker h2").textContent = tr("blocker.failed");
    // 401 — подпись Telegram не прошла: причина с сервера на русском и пользователю
    // ничего не скажет, а «откройте из бота» — единственное, что он может сделать.
    $("#blocker p").textContent = e.status === 401 ? tr("blocker.text") : e.message;
    return;
  }
  const b = state.boot;
  applyStaticTexts();
  state.preset = b.presets.some((p) => p.name === b.user.preset) ? b.user.preset : (b.presets[0] || {}).name;
  state.options = { ...b.defaults, look: "" };
  state.layout = loadLayout();
  // Запомненный выбор важнее умолчания: тема уже так и работает (`user.preset`),
  // а цвет до сих пор сбрасывался на каждом открытии приложения.
  const saved = (b.user && b.user.settings) || {};
  state.accent = saved.accent || b.defaults.accent || "theme";
  // Переключатели эффектов помнятся так же (`options.REMEMBERED` на сервере).
  // Нарезка — нет: её выбирают под конкретное видео на первом шаге.
  for (const input of $$("[data-option]")) {
    const key = input.dataset.option;
    if (typeof saved[key] === "boolean") state.options[key] = saved[key];
  }
  if (typeof saved.music === "boolean") state.options.music = saved.music;
  if (b.switches && !b.switches.includes("music")) state.options.music = false;
  state.options.music_volume = normalizedMusicVolume(saved.music_volume ?? state.options.music_volume);

  declareFonts();
  renderUser();
  renderLanguages();
  renderPresets();
  renderAccents();
  renderOptions();
  renderLimits();
  renderNext();
  renderBalance();
  initEdit();
  initEditor();
  initCover();
  initStrips();
  initSidebar();
  // Ширина строки и подписи плиток меряются шрифтами тем — до их загрузки
  // замер идёт по подставному системному и врёт в меньшую сторону: названия
  // приезжали обрезанными многоточием ровно на первом, холодном открытии.
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => {
      syncAllArrows();
      preview.render();
      if (state.screen === "invite") fitInvite();
    });
  }
  addEventListener("resize", () => { if (state.screen === "invite") fitInvite(); }, { passive: true });
  // Превью стоит на месте и одного размера — но размер этот зависит от высоты
  // окна (клавиатура, поворот, панель Telegram). Кегль субтитра считается от
  // высоты кадра, поэтому на смене размера кадр перерисовывается.
  if (window.ResizeObserver) {
    let h = 0;
    new ResizeObserver(([e]) => {
      const nh = Math.round(e.contentRect.height);
      if (nh && nh !== h) { h = nh; preview.render(); }
    }).observe($("#preview"));
  }
  syncTabbarHeight();
  // Вкладка в фоне — таймер не нужен; возврат к ней пересчитывает кадр.
  document.addEventListener("visibilitychange", syncPreview);

  for (const btn of $$("[data-nav]")) btn.addEventListener("click", () => { haptic(); go(btn.dataset.nav); });
  $("#back").addEventListener("click", () => { haptic(); goBack(); });
  for (const n of $$("[data-sheet-close]")) n.addEventListener("click", () => closeSheet());
  addEventListener("keydown", (ev) => { if (ev.key === "Escape") closeSheet(); });
  $("#history-open").addEventListener("click", openHistory);
  // Пока заказ создаётся, кнопка заперта: двойное нажатие заводило два заказа.
  $("#wata-resume-button").addEventListener("click", () => {
    const p = activeWata(); if (p) resumeWata(p).catch(() => {});
  });
  $("#pay").addEventListener("click", async () => {
    const btn = $("#pay");
    if (!state.pkg || !state.payMethod || btn.disabled) return;
    btn.disabled = true;
    try {
      if (state.payMethod === "stars") await buy(state.pkg);
      else await buyWata(state.pkg);
    } finally {
      btn.disabled = false;
    }
  });
  $("#invite-copy").addEventListener("click", async () => {
    const ok = await copyText(referralLink());
    haptic(ok ? "success" : "error");
    toast(ok ? tr("invite.copied") : referralLink());
  });
  $("#invite-share").addEventListener("click", shareInvite);
  $("#ref-period").addEventListener("click", openPeriod);
  $("#partner-go").addEventListener("click", becomePartner);
  $("#partner-terms").addEventListener("click", partnerTerms);
  $("#bell").addEventListener("click", openNotifications);
  const botChat = () => `https://t.me/${state.boot.bot_username}`;
  const links = () => state.boot.links || {};
  $("#open-channel").addEventListener("click", () => { haptic(); openLink(links().channel); });
  // Без контакта поддержки пишут самому боту: там есть кнопка «Поддержка».
  $("#open-support").addEventListener("click", () => { haptic(); openLink(links().support || botChat()); });
  $("#open-offer").addEventListener("click", () => { haptic(); openLink(links().offer); });
  $("#open-privacy").addEventListener("click", () => { haptic(); openLink(links().privacy); });

  // Вкладка приходит параметром `?screen=`, а не фрагментом: фрагмент занят
  // Telegram — в нём едут параметры запуска (`#tgWebAppData=…`).
  // Кнопка «Редактировать» под роликом в чате открывает `?screen=editor&job=<id>`.
  const query = new URLSearchParams(location.search);
  if (query.get("screen") === "editor") editor.jobId = query.get("job");
  if (query.get("unlock_job")) state.trialTarget = query.get("unlock_job");
  else {
    try { state.trialTarget = localStorage.getItem(trialTargetKey()); } catch (_) {}
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && state.boot && !state.boot.user.clean_export_unlocked)
      refreshBoot().catch(() => {});
  });
  restoreWata();
  go(query.get("screen") || (state.trialTarget && state.boot.user.clean_export_unlocked ? "videos" : "home"), { push: false });
  if (!["home", "videos", "studio", "cover"].includes(state.screen)) loadJobs();
}

main();
