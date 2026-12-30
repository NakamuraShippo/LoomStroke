"""Japanese fallback for new-document colour selection."""

NEW_DOCUMENT_COLOR_JA = {
    "Color Mode": "カラーモード",
    "RGB / 8 bit": "RGB / 8ビット",
    "RGB / 16 bit": "RGB / 16ビット",
    "CMYK / 8 bit": "CMYK / 8ビット",
    "CMYK / 16 bit": "CMYK / 16ビット",
    "Choose a CMYK ICC profile to create a CMYK document.": (
        "CMYK文書の作成に使用するCMYK ICCプロファイルを選択してください。"
    ),
    "This operation is not available in 16-bit documents yet.": (
        "この操作は16ビットの文書ではまだ使えません。"
    ),
    "A 32-bit image can only be viewed and exported. It cannot be edited.": (
        "32ビットの画像は、見ることと書き出すことだけができます。編集はできません。"
    ),
    "A 32-bit image cannot be saved as a LoomStroke project. Export it instead.": (
        "32ビットの画像は LoomStroke プロジェクトとして保存できません。書き出しを使ってください。"
    ),
    "32-bit Images (*.exr *.hdr *.tif *.tiff)": ("32ビット画像 (*.exr *.hdr *.tif *.tiff)"),
    "Exposure": ("露出"),
    "Reset to 0": ("0 に戻す"),
    "Changes only how bright the image is shown, in stops. The image itself stays the same.": (
        "画像の見える明るさだけを、段の単位で変えます。画像そのものは変わりません。"
    ),
    "The exposure cannot be changed because the GPU display is not in use.": (
        "GPUの表示が使われていないため、露出を変えられません。"
    ),
    "32-bit values (OpenEXR)": ("32ビットのまま (OpenEXR)"),
    "32-bit values (TIFF)": ("32ビットのまま (TIFF)"),
    "32-bit values (Radiance HDR)": ("32ビットのまま (Radiance HDR)"),
    "As shown, 16-bit (PNG)": ("見えているとおり・16ビット (PNG)"),
    "As shown, 8-bit (PNG)": ("見えているとおり・8ビット (PNG)"),
    "Keeps every value, also those above 1.0. The exposure is not applied.": (
        "1.0 を超える値も含めて、すべての値をそのまま残します。露出は反映しません。"
    ),
    "Keeps values above 1.0 less precisely, without transparency. The exposure is not applied.": (
        "1.0 を超える値も残しますが、精度が下がり、透明度は残りません。露出は反映しません。"
    ),
    "Writes the image as it looks now, at an exposure of {exposure} EV.": (
        "今見えているとおりに書き出します。露出は {exposure} EV です。"
    ),
    "OpenEXR Image (*.exr)": ("OpenEXR 画像 (*.exr)"),
    "Radiance HDR Image (*.hdr)": ("Radiance HDR 画像 (*.hdr)"),
    "New Document Failed": "新規文書を作成できませんでした",
    "Could not create the document. Check the CMYK profile and canvas size.": (
        "文書を作成できませんでした。CMYKプロファイルとキャンバスサイズを確認してください。"
    ),
}
