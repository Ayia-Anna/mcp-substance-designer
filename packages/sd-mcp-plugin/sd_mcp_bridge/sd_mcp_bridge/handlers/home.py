"""Scoped Designer UI navigation. Does not affect startup preferences."""


def home_screen(main, widgets, check_only=False):
    if main is None or widgets is None:
        return {"status": "unavailable", "clicked": False}
    if widgets.QApplication.activeModalWidget() is not None:
        return {"status": "modal_blocked", "clicked": False}
    labels = {
        "close home screen",
        "关闭主屏幕",
        "关闭主页",
        "关闭欢迎屏幕",
        "关闭欢迎页",
        "ホーム画面を閉じる",
    }
    # Use the loaded Designer translation catalog. Never match a generic Close button.
    translate = getattr(widgets.QApplication, "translate", None)
    if translate is not None:
        localized = translate("AlgHomeScreen", "Close home screen")
        if localized:
            labels.add(localized.replace("&", "").strip().casefold())

    # Designer 15.1.3 puts Alg::HomeScreen and the editor in sibling pages
    # of a top-level QStackedWidget, outside getMainWindow().findChildren().
    def matches():
        return [
            button
            for button in widgets.QApplication.allWidgets()
            if isinstance(button, widgets.QAbstractButton)
            and button.isVisible()
            and not button.isCheckable()
            and button.text().replace("&", "").strip().casefold() in labels
        ]

    buttons = matches()
    if len(buttons) != 1:
        return {"status": "ambiguous" if buttons else "not_detected", "clicked": False}
    button = buttons[0]
    if not button.isEnabled() or check_only:
        return {
            "status": "visible" if button.isEnabled() else "disabled",
            "clicked": False,
        }
    button.click()
    return {"status": "still_visible" if matches() else "closed", "clicked": True}
