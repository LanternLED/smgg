"""슬롯 및 미니슬롯에서 공유하는 커스텀 이모지 상수.

이모지 ID를 변경할 때는 이 파일만 수정하면 daily_claim.py와 cogs/slot.py에 함께 반영됩니다.
"""

SLOT_IDLE = "<a:slot:1300138026243981424>"
SLOT_INIT = SLOT_IDLE
SLOT_ROLLING = "<a:slot_rolling:1300138094644953088>"

# 심볼별 이모지: [1번 칸, 2번 칸, 3번 칸] 감속 애니메이션
ROLL_ICONS = {
    'cake': [
        '<a:slot1_cake:1300138335532224674>',
        '<a:slot2_cake:1300138577757339759>',
        '<a:slot3_cake:1300138756329967709>',
    ],
    'cookie': [
        '<a:slot1_cookie:1300138396756344840>',
        '<a:slot2_cookie:1300138615103557713>',
        '<a:slot3_cookie:1300138797987659786>',
    ],
    'bread': [
        '<a:slot1_bread:1300138319598059531>',
        '<a:slot2_bread:1300138561726582955>',
        '<a:slot3_bread:1300138740320309248>',
    ],
    'watermelon': [
        '<a:slot1_watermelon:1300138452062441704>',
        '<a:slot2_watermelon:1300138661861654578>',
        '<a:slot3_watermelon:1300138887661879346>',
    ],
    'apple': [
        '<a:slot1_apple:1300138283090575431>',
        '<a:slot2_apple:1300138503635734600>',
        '<a:slot3_apple:1300138691120992296>',
    ],
    'carrot': [
        '<a:slot1_carrot:1300138382223081562>',
        '<a:slot2_carrot:1300138593209159854>',
        '<a:slot3_carrot:1300138775329898538>',
    ],
    'baked_potato': [
        '<a:slot1_baked_potato:1300138303042883715>',
        '<a:slot2_baked_potato:1300138542730711060>',
        '<a:slot3_baked_potato:1300138716781744128>',
    ],
    'potato': [
        '<a:slot1_potato:1300138428834517004>',
        '<a:slot2_potato:1300138647470870528>',
        '<a:slot3_potato:1300138875817037874>',
    ],
    'poison': [
        '<a:slot1_poison:1300138412015091734>',
        '<a:slot2_poison:1300138627505848350>',
        '<a:slot3_poison:1300138813821292708>',
    ],
}
ANIMATED_ICONS = ROLL_ICONS

STATIC_ICONS = {
    'cake': '<:slot_cake:1300138205344960523>',
    'cookie': '<:slot_cookie:1300138224479637566>',
    'bread': '<:slot_bread:1300138195274432593>',
    'watermelon': '<:slot_watermelon:1300138265273303201>',
    'apple': '<:slot_apple:1300138174542254132>',
    'carrot': '<:slot_carrot:1300138214908231771>',
    'baked_potato': '<:slot_baked_potato:1300138185057239182>',
    'potato': '<:slot_potato:1300138247267291186>',
    'poison': '<a:slot_poison:1300138235921432586>',
}

# 당첨(또는 버스트) 라인에 속한 칸에 쓰는 번쩍이는 애니메이션 이모지
WINNING_ICONS = {
    'cake': '<a:sloto_cake:1300139130839367743>',
    'cookie': '<a:sloto_cookie:1300139166201282622>',
    'bread': '<a:sloto_bread:1300139116737990656>',
    'watermelon': '<a:sloto_watermelon:1300139208991703203>',
    'apple': '<a:sloto_apple:1300139082244165693>',
    'carrot': '<a:sloto_carrot:1300139151324217354>',
    'baked_potato': '<a:sloto_baked_potato:1300139103249240128>',
    'potato': '<a:sloto_potato:1300139194944978955>',
    'poison': '<a:sloto_poison:1300139179568791652>',
}

# 심볼별 이모지: [당첨(움직임), 비당첨(정지)]
STOP_ICONS = {
    symbol: [WINNING_ICONS[symbol], STATIC_ICONS[symbol]]
    for symbol in STATIC_ICONS
}

GOLDEN_EMOJIS = {
    'watermelon': {
        'initial': '<a:slotg_watermelon:1300138951511900211>',
        'final': '<a:slotgg_watermelon:1300139062715482254>',
    },
    'apple': {
        'initial': '<a:slotg_apple:1300138918095880242>',
        'final': '<a:slotgg_apple:1300139025222336662>',
    },
    'carrot': {
        'initial': '<a:slotg_carrot:1300138928833036351>',
        'final': '<a:slotgg_carrot:1300139044453220436>',
    },
}

GOLDEN_ICON = {
    symbol: (f'golden_{symbol}', variants['initial'], variants['final'])
    for symbol, variants in GOLDEN_EMOJIS.items()
}
