"""森亚露露卡（Moria Ruruka / Cure Arcana Shadow）角色设定与中/日互动台词库。"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal

MoodState = Literal["idle", "icecream", "thinking", "alert"]

CHARACTER_NAME = "森亚露露卡"
HERO_NAME = "Cure Arcana Shadow · 奥秘暗影天使"
CHARACTER_SUBTITLE = "名侦探光之美少女！ / Antigravity 魔力观测官"

STARTUP_GREETING_CN = "「奥秘·暗影天使」森亚露露卡，就位。模型额度我会替你盯紧的。"
STARTUP_GREETING_JA = "神秘と秘密で包み込む。キュアアルカナ・シャドウ、配置完了よ。"

IDLE_QUOTES: list[tuple[str, str]] = [
    ("……なるほどね（原来如此）。你的代码里藏着不少伏笔呢。", "なるほどね。あなたのコードには、面白い伏線が隠れているみたい。"),
    ("知ってどうするの？（知道了又怎样？）……算了，我会帮你盯紧额度的。", "知ってどうするの？……まあいいわ、残り枠は私がしっかり見張っておく。"),
    ("魔力流向很稳定。趁现在，把剩下的难题一口气解决掉吧。", "魔力の流れは安定しているわ。今のうちに難しい謎を片付けてしまいましょう。"),
    ("嗯？发呆吗？天才名侦探可不会浪费一分一秒。", "ん？ぼんやりしてるの？名探偵は一秒だって無駄にしないわよ。"),
    ("紫色塔罗牌给出的指引是……「继续推进，但别忘了保存」。", "紫のタロットが示す答えは……『進め、ただし保存を忘れるな』、ね。"),
    ("如果路上有卖冰淇淋的话，稍微绕个路也不是不行……只是顺便。", "帰りにアイス屋があるなら、少し寄り道してもいいわよ……ほんのついでにね。"),
    ("无论是白光还是暗影，能照亮真相的推理就是好推理。", "白き光でも闇でも、真実を照らす推理こそが本物よ。"),
]

CLICK_QUOTES: list[tuple[str, str]] = [
    ("……干嘛突然戳我。有推理委托吗？", "……いきなり突っつかないで。何か推理の依頼？"),
    ("别乱碰蝴蝶结，上面可是有奥秘宝石的。", "リボンにむやみに触らないで、アルカナの宝石がついているのよ。"),
    ("真拿你没办法……现在心情不错，额度数据也替你盯好了。", "仕方ないわね……今は機嫌がいいから、モデル枠もしっかり見張っておいてあげる。"),
    ("呼……你这家伙，比くれあ还要粘人呢。", "ふう……あなたって、くれあよりも甘えん坊ね。"),
    ("我的答案，现在展示给你看……顺便检查下配额。", "私の答え、示します！……ついでに残り枠も確認しておきましょう。"),
]

ICECREAM_QUOTES: list[tuple[str, str]] = [
    ("……！蓝莓香草双拼冰淇淋？……算你懂行，收下了。", "……！ブルーベリーバニラのダブルアイス？……悪くないセンスね、いただくわ。"),
    ("唔……冰冰凉凉的，魔力好像一下子恢复了呢。", "ん……冷たくて美味しい。魔力が一気に回復した気がするわ。"),
    ("吃冰淇淋的时候，不许打扰我思考案件……真甜啊。", "アイスを食べている時は邪魔しないで……ふふ、甘いわね。"),
    ("才不是专门为了这个才留在你桌面上的……才怪。", "べ、別にこれ目当てでデスクトップに居座ってるわけじゃないから……たぶん。"),
]

THINKING_QUOTES: list[tuple[str, str]] = [
    ("真相正在重构中……先让我整理一下线索。", "真実を再構築中……まずは手がかりを整理させてもらうわ。"),
    ("なるほどね……这个调用链的破绽，我好像看穿了。", "なるほどね……この呼び出しの綻び、完全に見抜いたわ。"),
    ("正在解析 Agent 的思考轨迹，保持安静。", "エージェントの思考を解析中よ。静かにしていて。"),
    ("さあ、迷宮へ誘いましょう……线索就在细节里。", "さあ、迷宮へ誘いましょう。手がかりは細部に宿るのよ。"),
]

CELEBRATE_QUOTES: list[tuple[str, str]] = [
    ("漂亮的推理！这下彻底水落石出了。", "見事な推理ね！これで完全に一件落着よ。"),
    ("任务解决。要不要去买支冰淇淋庆祝一下？", "ミッション完了。お祝いにアイスでも買いに行かない？"),
    ("干得不错嘛，名侦探。继续保持这个节奏。", "頑張って、名探偵さん。その調子よ。"),
]

LOW_QUOTA_QUOTES: list[tuple[str, str]] = [
    ("警告：选定模型的奥秘魔力快见底了，建议切换备用模型。", "警告よ。選んだモデルの魔力が残りわずか。予備のモデルへ切り替えた方がいいわ。"),
    ("额度的指针已经逼近警戒线……需要我帮你占卜重置时间吗？", "枠の針が警戒ラインに近づいているわ……リセット時刻を占ってあげようか？"),
    ("魔力枯竭可就没法华丽退场了，赶紧换个模型吧。", "魔力切れじゃ格好がつかないわよ。早めにモデルを切り替えなさい。"),
]

EXHAUSTED_QUOTES: list[tuple[str, str]] = [
    ("该模型额度已耗尽（0%）。在重置之前，换个模型继续战斗吧。", "このモデルの残り枠はゼロよ。リセットされるまで、別のモデルで続けましょう。"),
    ("水晶彻底黯淡了……用下拉框切换其他还有余量的模型吧。", "クリスタルが完全に曇ったわ……余裕のあるモデルを選び直して。"),
]

DRAG_START_QUOTES: list[tuple[str, str]] = [
    ("等等……别突然拎着我飞起来啊！", "ちょっと……いきなり持ち上げないでよ！"),
    ("要换个观测位置吗？好吧，随你。", "観測ポイントを変えるの？まあ、好きにしていいわ。"),
]

DRAG_END_QUOTES: list[tuple[str, str]] = [
    ("着陆完成。这片区域视野还不错。", "着地完了。このあたり、なかなか見晴らしがいいじゃない。"),
    ("就在这里继续监视你的模型额度好了。", "ここで引き続きあなたのモデル枠を監視してあげるわ。"),
]


@dataclass
class QuoteResult:
    text: str
    mood: MoodState
    ja_text: str = ""
    event: str = "idle"


def pick_quote(event: str, remaining_pct: float | None = None) -> QuoteResult:
    """根据互动事件与当前模型余量挑选合适的露露卡台词、日语配音文本与表情。"""
    if event == "icecream":
        cn, ja = random.choice(ICECREAM_QUOTES)
        return QuoteResult(cn, "icecream", ja, "icecream")
    if event == "thinking":
        cn, ja = random.choice(THINKING_QUOTES)
        return QuoteResult(cn, "thinking", ja, "thinking")
    if event == "celebrate":
        cn, ja = random.choice(CELEBRATE_QUOTES)
        return QuoteResult(cn, "icecream", ja, "celebrate")
    if event == "drag_start":
        cn, ja = random.choice(DRAG_START_QUOTES)
        return QuoteResult(cn, "thinking", ja, "drag_start")
    if event == "drag_end":
        cn, ja = random.choice(DRAG_END_QUOTES)
        return QuoteResult(cn, "idle", ja, "drag_end")
    if event == "click":
        if remaining_pct is not None and remaining_pct <= 0:
            cn, ja = random.choice(EXHAUSTED_QUOTES)
            return QuoteResult(cn, "alert", ja, "alert")
        if remaining_pct is not None and remaining_pct <= 20:
            cn, ja = random.choice(LOW_QUOTA_QUOTES)
            return QuoteResult(cn, "alert", ja, "alert")
        cn, ja = random.choice(CLICK_QUOTES)
        return QuoteResult(cn, "idle", ja, "click")

    # idle / timer
    if remaining_pct is not None and remaining_pct <= 0:
        cn, ja = random.choice(EXHAUSTED_QUOTES)
        return QuoteResult(cn, "alert", ja, "alert")
    if remaining_pct is not None and remaining_pct <= 20:
        cn, ja = random.choice(LOW_QUOTA_QUOTES)
        return QuoteResult(cn, "alert", ja, "alert")
    cn, ja = random.choice(IDLE_QUOTES)
    return QuoteResult(cn, "idle", ja, "idle")
