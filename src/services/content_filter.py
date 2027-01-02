import re
from typing import Optional, Tuple

try:
    from loguru import logger
except ImportError:
    import logging
    logger = logging.getLogger("ContentFilter")


# Common advertising keywords and phrases (lowercased)
AD_PATTERNS = [
    # Commercial & Services
    r"\b(срочный\s+выкуп|выкуп\s+авто|скупка\s+авто|автовыкуп)\b",
    r"\b(деньги\s+под\s+залог|автоломбард|займ|микрозайм|кредит\s+без\s+отказа)\b",
    r"\b(скидк[аиеу]|акци[яией]|распродаж[аеу]|промокод|спецпредложен[иея])\b",
    r"\b(ремонт\s+(квартир|стиральных|холодильников|телефонов|окон))\b",
    r"\b(натяжные\s+потолки|бурение\s+скважин|грузоперевозки\s+недорого)\b",
    r"\b(доставка\s+пиццы|доставка\s+роллов|доставка\s+цветов)\b",
    r"\b(купим\s+дорого|продам\s+гараж|сдам\s+квартиру|аренда\s+квартир)\b",
    r"\b(чип[- ]тюнинг|полировка\s+авто|химчистка\s+салона)\s+(со\s+скидкой|недорого|акция)",
    
    # Vacancies & Employment
    r"\b(требу[юе]тся|ваканси[яией]|ищем\s+сотрудник|набор\s+водител|набор\s+курьер)\b",
    r"\b(зарплат[аы]\s+от|з[/.]?п\s+от|(?:зарплат[аы]|з[/.]?п|оклад|доход|оплат[аы])\s*(?:от|до)?\s*\d+\s*тыс[.]?\s*руб[.]?|выплаты\s+ежедневн|доход\s+от)\b",
    r"\b(удаленн[аяую]+я?\s+работ[аеу]|подработк[аеу]|гибкий\s+график|без\s+опыта\s+работы)\b",
    
    # Financial / Crypto / Betting / Scam
    r"\b(крипт[а-я]*|биткоин[а-я]*|usdt|p2p|арбитраж[а-я]*)\b",
    r"\b(заработок[а-я]*|пассивн[а-я]+\s+доход[а-я]*|инвестиц[а-я]*\s+(?:под\s+\d+|с\s+доходностью|без\s+риск|в\s+крипт|от\s+\d+)|выплат[а-я]*\s+на\s+карт[а-я]*)\b",
    r"\b(без\s+вложений|легк[иео]+й?\s+заработок|доход\s+в\s+день)\b",
    r"\b(1xbet|казино|слоты|ставки\s+на\s+спорт|договорн[ыео]+й?\s+матч|выигрыш)\b",
    r"\b(таро|гороскоп|гадан[иея]|приворот|экстрасенс)\b",
    r"\b(водительские\s+права\s+без|купить\s+права|купить\s+диплом|пробить\s+номер|деанон)\b",
    
    # Channel Promos & Clickbait
    r"\b(по\s+рекламе\s+писать|размещение\s+рекламы|реклама\s*:\s*@)\b",
    r"\b(читать\s+(продолжение|далее)|продолжение\s+в\s+источнике|вход\s+по\s+ссылке)\b",
    r"\b(переход[а-я]*\s+по\s+ссылк[а-я]*|ссылк[а-я]*\s+в\s+(описании|профиле|шапке|закрепе|комментах))\b",
    r"\b(шок\s*!|видео\s+без\s+цензуры\s+в\s+закреп|переходи\s+в\s+наш\s+канал)\b",
    r"\b(наш\s+резервный\s+канал|подпишись\s+на\s+нас|подпишись\s*👇)\b",
]

# Compiled regex for fast matching
COMPILED_AD_REGEX = [re.compile(p, re.IGNORECASE) for p in AD_PATTERNS]

# Phone numbers or external URLs primarily meant for advertising
CONTACT_AD_REGEX = re.compile(
    r"(звоните|пишите|обращаться|тел[.]?|заказ[а-я]*)\s*[:—\-]?\s*(\+7|8)[\s\-(]?\d{3}[)\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}",
    re.IGNORECASE,
)

# Flood / Noise patterns
FLOOD_PATTERNS = [
    r"^(кто[- ]?(нибудь)?\s+знает|что\s+там|че\s+там|кто\s+в\s+курсе|почему\s+стоим|что\s+за\s+пробка|подскажите)\b.*",
    r"^(жесть|ого|ужас|кошмар|ппц|мда|шок|капец|пипец)[!.]*$",
    r"^(админ\s+(выложи|опубликуй|удали|ответь)|анон|анонимно)[!.]*$",
]
COMPILED_FLOOD_REGEX = [re.compile(p, re.IGNORECASE) for p in FLOOD_PATTERNS]

# Automotive, Traffic, Road Accident, and Infrastructure Patterns
AUTO_PATTERNS = [
    # Accidents, collisions, road incidents
    r"\b(дтп|авари[яиейю]|столкнов[а-я]*|столкнул[а-я]*|врез[а-я]*|перевернул[а-я]*|опрокинул[а-я]*|опрокидыван[а-я]*)\b",
    r"\b(сбил[аио]?|наезд|сбит[аоы]?|занос|кювет|лобов[оеых]+|всмятку|паровоз|догнал|догнали|помял[аио]?)\b",
    r"\b(пострадавш[иеых]+|погибш[иеых]+|жертв[а-я]*|травм[а-я]*|реанимаци[яиейю])\b",
    
    # Vehicles & transport
    r"\b(машин[аыеу]|автомобил[ьяейю]|авто|тачк[аиеу]|транспорт[а-я]*|транспортн[а-я]*)\b",
    r"\b(водитель[а-я]*|рул[емя]|шофер|автоледи|пешеход[а-я]*|пассажир[а-я]*)\b",
    r"\b(камаз|фура|фуры|грузовик[а-я]*|большегруз[а-я]*|тягач[а-я]*|прицеп[а-я]*|самосвал[а-я]*|газель)\b",
    r"\b(автобус[а-я]*|маршрутк[аиеу]|трамва[йяе]|троллейбус[а-я]*|пазик|микроавтобус[а-я]*)\b",
    r"\b(легковушк[аиеу]|седан|кроссовер|внедорожник|джип|универсал|хэтчбек|пикап)\b",
    r"\b(мотоцикл[а-я]*|мото|байкер[а-я]*|байк|скутер[а-я]*|мопед[а-я]*|самокат[а-я]*|электросамокат[а-я]*|питбайк|квадроцикл)\b",
    r"\b(такси|каршеринг|эвакуатор[а-я]*|трактор[а-я]*|спецтехник[а-я]*)\b",
    r"\b(тойот[аыеу]|хонд[аыеу]|ниссан|мазд[аыеу]|хендай|хендэ|киа|ваз|лада|уаз|жигули|бмв|мерседес|ауди|лексус|субару|чери|хавал|джили)\b",

    # Road infrastructure & conditions
    r"\b(пробк[аиеу]|затор[а-я]*|тягун|движени[еяю]|трафик)\b",
    r"\b(дорог[аеуи]|трасс[аеуи]|тракт[а-я]*|шоссе|магистрал[ьи]|проезд[а-я]*|улиц[аеыу])\b",
    r"\b(мост[а-я]*|путепровод|развязк[аеу]|перекрест[а-я]*|кольц[оа])\b",
    r"\b(светофор[а-я]*|полос[аеу]|обочин[аеу]|тротуар[а-я]*|бордюр[а-я]*|асфальт|яма|коле[яеи])\b",
    r"\b(гололед[а-я]*|наледь|гололедиц[аеу]|скользк[а-я]*|снегопад|снежн[а-я]*\s+накат|занос[а-я]*)\b",
    r"\b(перекрыт[оаы]?|перекрыли|объезд[а-я]*|ограничен[а-я]*\s+движени[яе]|ремонт\s+дорог|дорожн[а-я]*\s+работ)\b",
    r"\b(зебр[аеу]|пешеходн[а-я]*\s+переход|разметк[аеу]|дорожн[а-я]*\s+знак)\b",

    # Police, inspections, rules
    r"\b(гибдд|гаи|дпс|госавтоинспекци[яиейю]|инспектор[а-я]*\s+дпс|патрул[ьяейю]\s+дпс|экипаж\s+дпс)\b",
    r"\b(штраф[а-я]*|пдд|лишен[иея]\s+прав|трезв[а-я]*|пьян[а-я]*\s+за\s+рулем|алкотестер|рейд\s+гибдд)\b",
    r"\b(видеорегистратор[а-я]*|камер[аыеу]\s+(видеонаблюдения|фиксации)|запис[ьи]\s+регистратор)\b",

    # Specific Irkutsk landmarks & routes
    r"\b(байкальск[а-я]*\s+тракт|александровск[а-я]*\s+тракт|култукск[а-я]*\s+тракт)\b",
    r"\b(качугск[а-я]*\s+тракт|голоустненск[а-я]*\s+тракт|московск[а-я]*\s+тракт)\b",
    r"\b(плотин[аеу]\s+(гэс|иркутск)|академическ[а-я]*\s+мост|глазковск[а-я]*\s+мост|иннокентьевск[а-я]*\s+мост)\b",
    r"\b(маратовск[а-я]*\s+развязк|кольц[оа]\s+марат|ново[- ]?ленин[а-я]*|синюшк[а-я]*)\b",

    # Public transport & Municipal road management (e.g. admirk)
    r"\b(схем[аыеу]?\s+движени[яеи]|маршрут[а-я]*\s+(движени|автобус|транспорт|троллейбус|трамвай)|изменен[иея]*\s+маршрут)\b",
    r"\b(уборк[а-я]*\s+(улиц|дорог|снег)|очистк[а-я]*\s+(дорог|снег|улиц|тротуар)|вывоз\s+снег[а-я]*|снегоуборочн[а-я]*)\b",
    r"\b(противогололедн[а-я]*|посыпк[а-я]*\s+(песк|соль|пгм)|кдм|грейдер[а-я]*|коммунальн[а-я]*\s+техник|дорремстрой)\b",
    r"\b(ремонт\s+дорог[а-я]*|ямочн[а-я]*\s+ремонт|капитальн[а-я]*\s+ремонт\s+дорог|укладк[а-я]*\s+асфальт|фрезерован[а-я]*)\b",
    r"\b(остановк[а-я]*\s+(общественн|автобус|транспорт)|перенос\s+останов|расписани[ея]\s+движени)\b",

    # Federal Automotive News & Legislation (tachki, auto_manya, carsnosleep, AvtoPulse_news)
    r"\b(утильсбор[а-я]*|утилизационн[а-я]*\s+сбор[а-я]*)\b",
    r"\b(транспортн[а-я]*\s+налог[а-я]*|налог[а-я]*\s+на\s+(авто|роскошь|машин)|повышен[иея]*\s+налог)\b",
    r"\b(изменен[иея]*\s+в\s+пдд|нов[ыеая]+е?\s+правил[а-я]*\s+пдд|поправк[а-я]*\s+в\s+пдд|знак[а-я]*\s+пдд)\b",
    r"\b(осаго|каско|техосмотр[а-я]*|эптс|водительск[а-я]*\s+удостоверен[а-я]*|прав[ае]\s+водитель)\b",
    r"\b(бензин[а-я]*|дизельн[а-я]*\s+топлив|солярк[а-я]*|цен[аые]\s+на\s+(бензин|топливо|дизель|газ)|стоимост[ьи]\s+топлив|азс)\b",
    r"\b(авторынок[а-я]*|автопром[а-я]*|автоваз|лада\s+[a-zа-я]+|параллельн[а-я]*\s+импорт|растаможк[а-я]*|китайск[а-я]*\s+(авто|машин|кроссовер))\b",

    # Vehicle fires
    r"\b(горит\s+(машин|авто|грузовик|фура|газель)|сгорел[аои]?\s+(машин|авто|грузовик|фура)|автопожар|поджог\s+авто)\b",

    # New car releases, premieres, specs, auto industry & market (e.g. @drom)
    r"\b(новинк[аиеу]|рестайлинг[а-я]*|старт\s+продаж|дебют[а-я]*|премьер[аыеу]|поколени[еяю])\b",
    r"\b(концепт[- ]?кар[а-я]*|электрокар[а-я]*|электромобил[ьяейю]|гибрид[а-я]*|суперкар[а-я]*|гиперкар[а-я]*)\b",
    r"\b(комплектаци[яиейю]|цен[аые]\s+и\s+комплектаци|тест[- ]?драйв[а-я]*|обзор\s+(авто|машин|модел)|автосалон[а-я]*)\b",
    r"\b(двигател[ьяейю]|мотор[а-я]*|трансмисси[яиейю]|коробк[аеу]\s+передач|акпп|мкпп|вариатор[а-я]*|робот[а-я]*)\b",
    r"\b(полн[ыйаяое]+й?\s+привод|передн[ийяе]+й?\s+привод|задн[ийяе]+й?\s+привод|подвеск[аеу]|клиренс|лошадин[а-я]*\s+сил|л\.с\.)\b",
    r"\b(авторынок[а-я]*|автопром[а-я]*|дилер[а-я]*|продаж[аи]\s+авто|параллельн[а-я]*\s+импорт|растаможк[а-я]*|вторичк[аеу])\b",
    r"\b(дром|drom|news\.drom\.ru|auto\.ru|авто\.ру|за\s+рулем|мотор\.ру)\b",

    # Worldwide and Russian car brands (Latin and Cyrillic)
    r"\b(toyota|lexus|honda|nissan|infiniti|mazda|subaru|mitsubishi|suzuki|isuzu)\b",
    r"\b(hyundai|kia|genesis|daewoo|ssangyong|kg\s+mobility)\b",
    r"\b(bmw|mercedes[- ]?benz|mercedes|audi|volkswagen|vw|porsche|opel|volvo|skoda|seat)\b",
    r"\b(renault|peugeot|citroen|fiat|alfa\s+romeo|jaguar|land\s+rover|range\s+rover|mini|bentley|rolls[- ]?royce|aston\s+martin|ferrari|lamborghini|maserati)\b",
    r"\b(ford|chevrolet|cadillac|gmc|buick|chrysler|dodge|jeep|ram|lincoln|tesla)\b",
    r"\b(geely|chery|haval|great\s+wall|gwm|changan|exeed|omoda|jaecoo|tank|jetour|zeekr|li\s+auto|lixiang|voyah|byd|hongqi|gac|dongfeng|faw|baic|kaiyi|belgee|forthing|seres|avatr|nio|xpeng|xiaomi\s+su7)\b",
    r"\b(лада|lada|ваз|уаз|газ|камаз|москвич|соллерс|sollers|атом|auris|aurus|аурус|auris\s+senat|auris\s+komendant|aurus\s+senat|aurus\s+komendant|evolute|амберавто)\b",

    # Road curiosities, humor, dashcam moments, and car culture
    r"\b(курьез[а-я]*|смешн[а-я]*|прикол[а-я]*|юмор[а-я]*|забавн[а-я]*|нелеп[а-я]*)\b",
    r"\b(автоюмор|автоприкол[а-я]*|автомем[а-я]*|водятел[а-я]*|водитель\s+дня|мастер\s+парковк[а-я]*)\b",
    r"\b(необычн[а-я]*\s+(авто|машин|транспорт|тюнинг|ситуаци|случай|инцидент|парковк))\b",
    r"\b(видеорегистратор\s+снял|запис[ьи]\s+регистратор[а-я]*|момент\s+попал\s+на\s+видео|кадр[ыа]\s+с\s+камер)\b",
    r"\b(тюнинг[а-я]*|самоделк[а-я]*|кастом[а-я]*|автозвук[а-я]*|драг[- ]?рейсинг|дрифт[а-я]*)\b",
]
COMPILED_AUTO_REGEX = [re.compile(p, re.IGNORECASE) for p in AUTO_PATTERNS]


class ContentFilter:
    """Fast rule-based filter to discard advertising, spam, uninformative flood, and off-topic posts."""

    @staticmethod
    def _normalize_yo(text: str) -> str:
        """Normalize Russian 'ё'/'Ё' to 'е'/'Е' on a working copy for regex matching."""
        return text.replace("ё", "е").replace("Ё", "Е")

    @classmethod
    def is_auto_related(cls, text: str) -> bool:
        """Check whether text contains automotive, traffic, road, or accident keywords."""
        if not text:
            return False
        norm_text = cls._normalize_yo(text.strip())
        for r in COMPILED_AUTO_REGEX:
            if r.search(norm_text):
                return True
        return False

    @classmethod
    def check_is_clean(
        cls,
        text: str,
        has_media: bool = False,
        min_length_no_media: int = 15,
        require_auto_topic: bool = True,
    ) -> Tuple[bool, Optional[str]]:
        """
        Evaluate text for spam, advertisement, flood, and thematic relevance.
        
        Returns:
            Tuple[bool, Optional[str]]: (is_passed, rejection_reason)
            If is_passed is False, rejection_reason contains the explanation.
        """
        clean_text = (text or "").strip()
        norm_text = cls._normalize_yo(clean_text)

        # 1. Empty or too short flood
        if not clean_text and not has_media:
            return False, "Пустое сообщение без медиа"

        if not has_media and len(clean_text) < min_length_no_media:
            return False, f"Слишком короткое сообщение ({len(clean_text)} симв.) без медиа"

        # 2. Check flood one-liners
        for r in COMPILED_FLOOD_REGEX:
            if r.match(norm_text):
                return False, "Флуд / неинформативная реплика"

        # 3. Check commercial / spam patterns
        for r in COMPILED_AD_REGEX:
            match = r.search(norm_text)
            if match:
                matched_phrase = match.group(0)
                # Allow legitimate automotive journalism citations (e.g. Drom.ru, ZR, Auto.ru)
                if any(kw in matched_phrase.lower() for kw in ["читать далее", "продолжение", "далее"]) and re.search(
                    r"(drom\.ru|t\.me/drom|auto\.ru|zr\.ru|motor\.ru)", norm_text, re.IGNORECASE
                ):
                    continue
                # Allow official road-safety campaigns and traffic-fine discount news
                if re.match(r"^(?:акци|скидк)", matched_phrase, re.IGNORECASE) and re.search(
                    r"(?:акци[яией]\s+(?:гибдд|дпс|госавтоинспекц|мвд|«внимание)"
                    r"|(?:гибдд|дпс|госавтоинспекц)[а-я\s]{0,30}акци[яией]"
                    r"|скидк[аиеу]\s+(?:\d+\s*%\s+)?на\s+(?:оплату\s+)?штраф)",
                    norm_text,
                    re.IGNORECASE,
                ):
                    continue
                logger.info(f"Filtered out advertisement match: '{matched_phrase}'")
                return False, f"Реклама или спам (маркер: '{matched_phrase}')"

        # 4. Check contact advertisement pattern (e.g. 'Звоните: 8900...')
        if CONTACT_AD_REGEX.search(norm_text):
            # Verify if it's not a search for witnesses
            if not re.search(r"(свидетел|очевидц|момент\s+дтп|запис[ьи]\s+регистратор)", norm_text, re.IGNORECASE):
                logger.info("Filtered out commercial contact info")
                return False, "Рекламные контакты / телефон"

        # 5. Check automotive / traffic / road thematic relevance
        if require_auto_topic:
            if not cls.is_auto_related(norm_text):
                logger.info(f"Filtered out off-topic non-auto post: '{clean_text[:60]}'")
                return False, "Не относится к автомобильной или дорожной тематике (оффтоп/городской флуд)"

        return True, None
