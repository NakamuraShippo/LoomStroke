"""Drawing figure strings, shared by runtime fallback and compiled catalogs."""

# ruff: noqa: E501, RUF001, SIM905 - multilingual translation rows

from .drawing_figure_hand_translations import HAND_CATALOGS
from .drawing_figure_user_preset_translations import CATALOGS as USER_PRESET_CATALOGS

SOURCES = (
    "Add drawing figure|Drawing figure|Could not add drawing figure|Edit pose|Apply pose|Pose assistance|Pin / unpin joint|OpenPose layer|Drag joints; Alt-drag changes depth. Pink joints are pinned.|Export OpenPose|Could not export OpenPose|Standing|Arms out|Sitting|Walking|Crouching|Reaching"
).split("|")
TORSO = "Pelvis|Waist|Chest|Neck|Head".split("|")
LIMBS = "Collar|Shoulder|Elbow|Wrist|Hip|Knee|Ankle".split("|")
_ROWS = {
    "ja": (
        "デッサン人形を追加|デッサン人形|デッサン人形を追加できませんでした|ポーズ編集|ポーズを適用|ポーズ補正|関節を固定・解除|OpenPoseレイヤー|関節をドラッグして操作、Alt＋ドラッグで奥行きを変更。ピンクは固定した関節です。|OpenPoseを書き出す|OpenPoseを書き出せませんでした|立ち姿|腕を広げる|座り姿|歩き姿|しゃがみ姿|手を伸ばす",
        "骨盤|腰|胸|首|頭",
        "鎖骨|肩|肘|手首|股関節|膝|足首",
        "左{}",
        "右{}",
    ),
    "zh_CN": (
        "添加绘画人偶|绘画人偶|无法添加绘画人偶|编辑姿势|应用姿势|姿势辅助|固定／解除固定关节|OpenPose图层|拖动关节；按住Alt拖动可调整深度。粉色关节已固定。|导出OpenPose|无法导出OpenPose|站立|展开双臂|坐姿|行走|蹲姿|伸手",
        "骨盆|腰部|胸部|颈部|头部",
        "锁骨|肩部|肘部|手腕|髋部|膝盖|脚踝",
        "左{}",
        "右{}",
    ),
    "zh_Hant": (
        "新增繪畫人偶|繪畫人偶|無法新增繪畫人偶|編輯姿勢|套用姿勢|姿勢輔助|固定／解除固定關節|OpenPose圖層|拖曳關節；按住Alt拖曳可調整深度。粉紅色關節已固定。|匯出OpenPose|無法匯出OpenPose|站立|展開雙臂|坐姿|行走|蹲姿|伸手",
        "骨盆|腰部|胸部|頸部|頭部",
        "鎖骨|肩部|肘部|手腕|髖部|膝蓋|腳踝",
        "左{}",
        "右{}",
    ),
    "ko": (
        "데생 인형 추가|데생 인형|데생 인형을 추가하지 못했습니다|포즈 편집|포즈 적용|포즈 보정|관절 고정 / 해제|OpenPose 레이어|관절을 드래그하세요. Alt를 누른 채 드래그하면 깊이가 변경됩니다. 분홍색 관절은 고정되어 있습니다.|OpenPose 내보내기|OpenPose를 내보내지 못했습니다|서기|팔 벌리기|앉기|걷기|쪼그려 앉기|손 뻗기",
        "골반|허리|가슴|목|머리",
        "쇄골|어깨|팔꿈치|손목|고관절|무릎|발목",
        "왼쪽 {}",
        "오른쪽 {}",
    ),
    "es": (
        "Añadir figura de dibujo|Figura de dibujo|No se pudo añadir la figura de dibujo|Editar pose|Aplicar pose|Asistencia de pose|Fijar / liberar articulación|Capa OpenPose|Arrastra las articulaciones; Alt y arrastrar cambia la profundidad. Las articulaciones rosas están fijadas.|Exportar OpenPose|No se pudo exportar OpenPose|De pie|Brazos abiertos|Sentado|Caminando|En cuclillas|Extendiendo el brazo",
        "Pelvis|Cintura|Pecho|Cuello|Cabeza",
        "Clavícula|Hombro|Codo|Muñeca|Cadera|Rodilla|Tobillo",
        "Izquierda: {}",
        "Derecha: {}",
    ),
    "ar": (
        "إضافة مجسم للرسم|مجسم الرسم|تعذرت إضافة مجسم الرسم|تحرير الوضعية|تطبيق الوضعية|مساعدة الوضعية|تثبيت المفصل / تحريره|طبقة OpenPose|اسحب المفاصل؛ السحب مع Alt يغيّر العمق. المفاصل الوردية مثبتة.|تصدير OpenPose|تعذر تصدير OpenPose|وقوف|ذراعان ممدودتان|جلوس|مشي|قرفصاء|مد الذراع",
        "الحوض|الخصر|الصدر|الرقبة|الرأس",
        "الترقوة|الكتف|المرفق|المعصم|الورك|الركبة|الكاحل",
        "يسار: {}",
        "يمين: {}",
    ),
    "hi": (
        "ड्रॉइंग पुतला जोड़ें|ड्रॉइंग पुतला|ड्रॉइंग पुतला नहीं जोड़ा जा सका|मुद्रा संपादित करें|मुद्रा लागू करें|मुद्रा सहायता|जोड़ स्थिर करें / छोड़ें|OpenPose परत|जोड़ों को खींचें; Alt के साथ खींचने से गहराई बदलती है। गुलाबी जोड़ स्थिर हैं।|OpenPose निर्यात करें|OpenPose निर्यात नहीं हो सका|खड़े होना|बाहें फैलाना|बैठना|चलना|उकड़ूँ बैठना|हाथ बढ़ाना",
        "श्रोणि|कमर|छाती|गर्दन|सिर",
        "हंसली|कंधा|कोहनी|कलाई|कूल्हा|घुटना|टखना",
        "बायाँ: {}",
        "दायाँ: {}",
    ),
    "pt_BR": (
        "Adicionar manequim de desenho|Manequim de desenho|Não foi possível adicionar o manequim|Editar pose|Aplicar pose|Assistência de pose|Fixar / liberar articulação|Camada OpenPose|Arraste as articulações; Alt e arrastar altera a profundidade. As articulações rosas estão fixadas.|Exportar OpenPose|Não foi possível exportar OpenPose|Em pé|Braços abertos|Sentado|Caminhando|Agachado|Estendendo o braço",
        "Pelve|Cintura|Peito|Pescoço|Cabeça",
        "Clavícula|Ombro|Cotovelo|Pulso|Quadril|Joelho|Tornozelo",
        "Esquerda: {}",
        "Direita: {}",
    ),
    "bn": (
        "আঁকার পুতুল যোগ করুন|আঁকার পুতুল|আঁকার পুতুল যোগ করা যায়নি|ভঙ্গি সম্পাদনা করুন|ভঙ্গি প্রয়োগ করুন|ভঙ্গি সহায়তা|জয়েন্ট স্থির করুন / ছাড়ুন|OpenPose স্তর|জয়েন্ট টানুন; Alt ধরে টানলে গভীরতা বদলায়। গোলাপি জয়েন্ট স্থির করা আছে।|OpenPose রপ্তানি করুন|OpenPose রপ্তানি করা যায়নি|দাঁড়ানো|হাত ছড়ানো|বসা|হাঁটা|উবু হয়ে বসা|হাত বাড়ানো",
        "শ্রোণি|কোমর|বুক|ঘাড়|মাথা",
        "কলারবোন|কাঁধ|কনুই|কবজি|নিতম্ব|হাঁটু|গোড়ালি",
        "বাম: {}",
        "ডান: {}",
    ),
    "ru": (
        "Добавить манекен для рисования|Манекен для рисования|Не удалось добавить манекен|Изменить позу|Применить позу|Помощь при позировании|Закрепить / освободить сустав|Слой OpenPose|Перетаскивайте суставы; Alt с перетаскиванием меняет глубину. Розовые суставы закреплены.|Экспорт OpenPose|Не удалось экспортировать OpenPose|Стоя|Руки в стороны|Сидя|Ходьба|На корточках|Вытянутая рука",
        "Таз|Талия|Грудь|Шея|Голова",
        "Ключица|Плечо|Локоть|Запястье|Бедро|Колено|Лодыжка",
        "Слева: {}",
        "Справа: {}",
    ),
}
_ROWS["zh_TW"] = _ROWS["zh_Hant"]


def _catalogs() -> dict[str, dict[str, str]]:
    catalogs = {"en": dict.fromkeys(SOURCES + TORSO, "")}
    catalogs["en"] = {key: key for key in SOURCES + TORSO}
    for side in ("Left", "Right"):
        catalogs["en"].update({f"{side} {limb}": f"{side} {limb}" for limb in LIMBS})
    for locale, (actions, torso, limbs, left, right) in _ROWS.items():
        catalog = dict(zip(SOURCES, actions.split("|"), strict=True))
        catalog.update(zip(TORSO, torso.split("|"), strict=True))
        for side, template in (("Left", left), ("Right", right)):
            catalog.update(
                {
                    f"{side} {key}": template.format(value)
                    for key, value in zip(LIMBS, limbs.split("|"), strict=True)
                }
            )
        catalogs[locale] = catalog
    return catalogs


CATALOGS = _catalogs()

ROTATION_HINT = (
    "Drag joints to move; drag XYZ rings to rotate. Alt-drag changes depth. Pink joints are pinned."
)
_ROTATION_HINTS = {
    "en": ROTATION_HINT,
    "ja": "関節をドラッグして移動、XYZリングをドラッグして回転。Alt＋ドラッグで奥行きを変更。ピンクは固定した関節です。",
    "zh_CN": "拖动关节移动，拖动XYZ圆环旋转。按住Alt拖动可调整深度。粉色关节已固定。",
    "zh_Hant": "拖曳關節以移動，拖曳XYZ圓環以旋轉。按住Alt拖曳可調整深度。粉紅色關節已固定。",
    "ko": "관절을 드래그하여 이동하고 XYZ 링을 드래그하여 회전합니다. Alt를 누른 채 드래그하면 깊이가 변경됩니다. 분홍색 관절은 고정되어 있습니다.",
    "es": "Arrastra las articulaciones para moverlas y los anillos XYZ para girarlas. Alt al arrastrar cambia la profundidad. Las articulaciones rosas están fijadas.",
    "ar": "اسحب المفاصل لتحريكها وحلقات XYZ لتدويرها. السحب مع Alt يغير العمق. المفاصل الوردية مثبتة.",
    "hi": "जोड़ों को खींचकर हिलाएँ और XYZ रिंग खींचकर घुमाएँ। Alt के साथ खींचने से गहराई बदलती है। गुलाबी जोड़ स्थिर हैं।",
    "pt_BR": "Arraste as articulações para mover e os anéis XYZ para girar. Alt ao arrastar altera a profundidade. Articulações rosas estão fixadas.",
    "bn": "জয়েন্ট টেনে সরান এবং XYZ রিং টেনে ঘোরান। Alt চেপে টানলে গভীরতা বদলায়। গোলাপি জয়েন্ট স্থির করা আছে।",
    "ru": "Перетаскивайте суставы для перемещения, а кольца XYZ — для вращения. Alt с перетаскиванием меняет глубину. Розовые суставы закреплены.",
}
for _locale, _hint in _ROTATION_HINTS.items():
    CATALOGS[_locale][ROTATION_HINT] = _hint

_RESET_PART_TEXTS = {
    "en": "Reset selected part",
    "ja": "選択部位を初期姿勢に戻す",
    "zh_CN": "重置所选部位",
    "zh_Hant": "重設所選部位",
    "zh_TW": "重設所選部位",
    "ko": "선택한 부위 초기화",
    "es": "Restablecer parte seleccionada",
    "ar": "إعادة ضبط الجزء المحدد",
    "hi": "चयनित अंग रीसेट करें",
    "pt_BR": "Redefinir parte selecionada",
    "bn": "নির্বাচিত অংশ রিসেট করুন",
    "ru": "Сбросить выбранную часть",
}
for _locale, _text in _RESET_PART_TEXTS.items():
    CATALOGS[_locale]["Reset selected part"] = _text

for _locale, _hand_catalog in HAND_CATALOGS.items():
    CATALOGS[_locale].update(_hand_catalog)

for _locale, _pose_catalog in USER_PRESET_CATALOGS.items():
    CATALOGS[_locale].update(_pose_catalog)

CASCADEUR_SOURCES = (
    "Cascadeur Live Pose",
    "Waiting for Cascadeur…",
    "Receiving Cascadeur pose",
    "Cascadeur connection paused",
    "Could not start Cascadeur pose receiver.",
    "The drawing figure changed. Reopen the Cascadeur preview.",
    "Start the LoomStroke Live Pose command in Cascadeur with the character in a T-pose.",
    "Could not render Cascadeur pose.",
    "Could not apply Cascadeur pose.",
)
_CASCADEUR_ROWS = {
    "en": CASCADEUR_SOURCES,
    "ja": (
        "Cascadeurのライブポーズ",
        "Cascadeurからの接続を待っています…",
        "Cascadeurのポーズを受信しています",
        "Cascadeurからの受信が止まりました",
        "Cascadeurのポーズ受信を開始できませんでした。",
        "デッサン人形が変更されました。Cascadeurのプレビューを開き直してください。",
        "CascadeurでキャラクターをTポーズにし、LoomStroke Live Poseコマンドを実行してください。",
        "Cascadeurのポーズをプレビューできませんでした。",
        "Cascadeurのポーズを適用できませんでした。",
    ),
    "zh_CN": (
        "Cascadeur 实时姿势",
        "正在等待 Cascadeur…",
        "正在接收 Cascadeur 姿势",
        "Cascadeur 连接已暂停",
        "无法启动 Cascadeur 姿势接收器。",
        "绘画人偶已更改。请重新打开 Cascadeur 预览。",
        "在 Cascadeur 中将角色设为 T 形姿势，然后运行 LoomStroke Live Pose 命令。",
        "无法渲染 Cascadeur 姿势。",
        "无法应用 Cascadeur 姿势。",
    ),
    "zh_Hant": (
        "Cascadeur 即時姿勢",
        "正在等待 Cascadeur…",
        "正在接收 Cascadeur 姿勢",
        "Cascadeur 連線已暫停",
        "無法啟動 Cascadeur 姿勢接收器。",
        "繪畫人偶已變更。請重新開啟 Cascadeur 預覽。",
        "在 Cascadeur 中將角色設為 T 形姿勢，再執行 LoomStroke Live Pose 指令。",
        "無法繪製 Cascadeur 姿勢。",
        "無法套用 Cascadeur 姿勢。",
    ),
    "ko": (
        "Cascadeur 실시간 포즈",
        "Cascadeur 연결 대기 중…",
        "Cascadeur 포즈 수신 중",
        "Cascadeur 연결이 일시 중지되었습니다",
        "Cascadeur 포즈 수신기를 시작하지 못했습니다.",
        "데생 인형이 변경되었습니다. Cascadeur 미리보기를 다시 여세요.",
        "Cascadeur에서 캐릭터를 T 포즈로 맞춘 다음 LoomStroke Live Pose 명령을 실행하세요.",
        "Cascadeur 포즈를 렌더링하지 못했습니다.",
        "Cascadeur 포즈를 적용하지 못했습니다.",
    ),
    "es": (
        "Pose de Cascadeur en directo",
        "Esperando a Cascadeur…",
        "Recibiendo la pose de Cascadeur",
        "Conexión con Cascadeur en pausa",
        "No se pudo iniciar el receptor de poses de Cascadeur.",
        "La figura de dibujo ha cambiado. Vuelve a abrir la vista previa de Cascadeur.",
        "En Cascadeur, coloca al personaje en pose de T y ejecuta el comando LoomStroke Live Pose.",
        "No se pudo renderizar la pose de Cascadeur.",
        "No se pudo aplicar la pose de Cascadeur.",
    ),
    "ar": (
        "وضعية Cascadeur المباشرة",
        "بانتظار Cascadeur…",
        "جارٍ تلقي وضعية Cascadeur",
        "اتصال Cascadeur متوقف مؤقتًا",
        "تعذر بدء تشغيل مستقبل وضعيات Cascadeur.",
        "تغير مجسم الرسم. أعد فتح معاينة Cascadeur.",
        "في Cascadeur، ضع الشخصية في وضعية T ثم شغّل أمر LoomStroke Live Pose.",
        "تعذر تصيير وضعية Cascadeur.",
        "تعذر تطبيق وضعية Cascadeur.",
    ),
    "hi": (
        "Cascadeur की लाइव मुद्रा",
        "Cascadeur का इंतज़ार है…",
        "Cascadeur की मुद्रा मिल रही है",
        "Cascadeur से कनेक्शन रुका हुआ है",
        "Cascadeur की मुद्राएँ पाने वाला रिसीवर शुरू नहीं हो सका।",
        "चित्रांकन की आकृति बदल गई है। Cascadeur का पूर्वावलोकन फिर से खोलें।",
        "Cascadeur में पात्र को T-मुद्रा में रखें, फिर LoomStroke Live Pose कमांड चलाएँ।",
        "Cascadeur की मुद्रा रेंडर नहीं हो सकी।",
        "Cascadeur की मुद्रा लागू नहीं हो सकी।",
    ),
    "pt_BR": (
        "Pose do Cascadeur ao vivo",
        "Aguardando o Cascadeur…",
        "Recebendo a pose do Cascadeur",
        "Conexão com o Cascadeur pausada",
        "Não foi possível iniciar o receptor de poses do Cascadeur.",
        "A figura de desenho mudou. Reabra a prévia do Cascadeur.",
        "No Cascadeur, coloque o personagem na pose em T e execute o comando LoomStroke Live Pose.",
        "Não foi possível renderizar a pose do Cascadeur.",
        "Não foi possível aplicar a pose do Cascadeur.",
    ),
    "bn": (
        "Cascadeur-এর লাইভ ভঙ্গি",
        "Cascadeur-এর জন্য অপেক্ষা করা হচ্ছে…",
        "Cascadeur থেকে ভঙ্গি নেওয়া হচ্ছে",
        "Cascadeur-এর সংযোগ সাময়িকভাবে থেমেছে",
        "Cascadeur থেকে ভঙ্গি নেওয়া শুরু করা যায়নি।",
        "আঁকার অবয়ব বদলে গেছে। Cascadeur-এর পূর্বরূপ আবার খুলুন।",
        "Cascadeur-এ চরিত্রটিকে T-ভঙ্গিতে রেখে LoomStroke Live Pose কমান্ড চালান।",
        "Cascadeur-এর ভঙ্গি রেন্ডার করা যায়নি।",
        "Cascadeur-এর ভঙ্গি প্রয়োগ করা যায়নি।",
    ),
    "ru": (
        "Позы из Cascadeur в реальном времени",
        "Ожидание Cascadeur…",
        "Получение позы из Cascadeur",
        "Соединение с Cascadeur приостановлено",
        "Не удалось запустить приём поз из Cascadeur.",
        "Манекен для рисования изменился. Откройте окно предпросмотра Cascadeur заново.",
        "В Cascadeur поставьте персонажа в Т-позу и запустите команду LoomStroke Live Pose.",
        "Не удалось отобразить позу из Cascadeur.",
        "Не удалось применить позу из Cascadeur.",
    ),
}
_CASCADEUR_ROWS["zh_TW"] = _CASCADEUR_ROWS["zh_Hant"]
for _locale, _row in _CASCADEUR_ROWS.items():
    CATALOGS[_locale].update(zip(CASCADEUR_SOURCES, _row, strict=True))

_FIGURE_ACTION_SOURCES = (
    "Create a depth map layer from this figure",
    "Could not create a depth map from this figure.",
    "The last received pose is kept when you close this window.",
)
_FIGURE_ACTION_ROWS = {
    "en": _FIGURE_ACTION_SOURCES,
    "ja": (
        "この人形から深度マップレイヤーを作成",
        "この人形から深度マップを作成できませんでした。",
        "このウィンドウを閉じると、最後に受信したポーズが確定します。",
    ),
    "zh_CN": (
        "从此人偶创建深度图图层",
        "无法从此人偶创建深度图。",
        "关闭此窗口时会保留最后收到的姿势。",
    ),
    "zh_Hant": (
        "從此人偶建立深度圖圖層",
        "無法從此人偶建立深度圖。",
        "關閉此視窗時會保留最後收到的姿勢。",
    ),
    "ko": (
        "이 인형에서 깊이 맵 레이어 만들기",
        "이 인형에서 깊이 맵을 만들 수 없습니다.",
        "이 창을 닫으면 마지막으로 받은 포즈가 유지됩니다.",
    ),
    "es": (
        "Crear una capa de mapa de profundidad a partir de esta figura",
        "No se pudo crear un mapa de profundidad a partir de esta figura.",
        "Al cerrar esta ventana, se conserva la última pose recibida.",
    ),
    "ar": (
        "إنشاء طبقة خريطة عمق من هذا المجسم",
        "تعذر إنشاء خريطة عمق من هذا المجسم.",
        "يتم الاحتفاظ بآخر وضعية تم تلقيها عند إغلاق هذه النافذة.",
    ),
    "hi": (
        "इस पुतले से गहराई मैप की परत बनाएँ",
        "इस पुतले से गहराई मैप नहीं बनाया जा सका।",
        "यह विंडो बंद करने पर आखिरी प्राप्त मुद्रा बनी रहती है।",
    ),
    "pt_BR": (
        "Criar uma camada de mapa de profundidade a partir deste manequim",
        "Não foi possível criar um mapa de profundidade a partir deste manequim.",
        "Ao fechar esta janela, a última pose recebida é mantida.",
    ),
    "bn": (
        "এই পুতুল থেকে গভীরতা মানচিত্রের স্তর তৈরি করুন",
        "এই পুতুল থেকে গভীরতা মানচিত্র তৈরি করা যায়নি।",
        "এই উইন্ডো বন্ধ করলে সর্বশেষ পাওয়া ভঙ্গিটি বজায় থাকে।",
    ),
    "ru": (
        "Создать слой карты глубины из этого манекена",
        "Не удалось создать карту глубины из этого манекена.",
        "При закрытии этого окна сохраняется последняя полученная поза.",
    ),
}
_FIGURE_ACTION_ROWS["zh_TW"] = _FIGURE_ACTION_ROWS["zh_Hant"]
for _locale, _row in _FIGURE_ACTION_ROWS.items():
    CATALOGS[_locale].update(zip(_FIGURE_ACTION_SOURCES, _row, strict=True))
