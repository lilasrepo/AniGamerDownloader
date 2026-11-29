#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core.catalog: parsers for the public catalog pages + the sn_list append rule.

The HTML below is hand-trimmed to the structure seen on the live site
(2026-11): only the elements the parsers read, plus a little noise around them.
"""

import json
import unittest

import tests  # noqa: F401  (installs the no-network guard)
from core import catalog


HOME = """
<div class='programlist-wrap'>
<div class='day-list '>
<h3 class='day-title'>週一</h3>
<a href='animeVideo.php?sn=52855' class='text-anime-info'>
<span class='text-anime-time'>00:00</span>
<div class='text-anime-detail'><p class='text-anime-name'>來自遠方</p><p class='text-anime-number'>第8集</p></div>
</a>
<a href='animeVideo.php?sn=52844' class='text-anime-info'>
<span class='text-anime-time'>12:00</span>
<div class='text-anime-detail'><p class='text-anime-name'>某作 第二季</p><p class='text-anime-number'>第8集</p></div>
</a>
</div>
<div class='day-list '>
<h3 class='day-title'>週二</h3>
</div>
<div class='day-list '>
<h3 class='day-title'>週日</h3>
<a href='https://ani.gamer.com.tw/animeVideo.php?sn=52857' class='text-anime-info'>
<span class='text-anime-time'>23:45</span>
<div class='text-anime-detail'><p class='text-anime-name'>殺手旅店</p><p class='text-anime-number'>第21集</p></div>
</a>
<a href='animeRule.php' class='text-anime-info'>not a video</a>
</div>
</div>
"""

LIST = """
<ul class="filter-items"><li data-ani-list-sort="1">依年份排列</li><li data-ani-list-sort="2">依月人氣排序</li></ul>
<a href='animeList.php?tags=全部&category=全部&target=全部&sort=1'>全部</a>
<a href='animeList.php?tags=動作&category=全部&target=全部&sort=1'>動作</a>
<a href='animeList.php?tags=全部&category=電影&target=闔家觀賞&sort=1'>電影</a>
<div class="theme-list-block">
<a href='animeRef.php?sn=114188' class='theme-list-main'>
<img class='theme-img lazyload' src='data:image/gif;base64,R0lGOD' data-src='https://p2.example/0000148362.JPG' alt=''>
<div class='show-view-number'><i class='material-icons'>remove_red_eye</i><p>3.8萬</p></div>
<div class='theme-info-block'><p class='theme-name'>闇機 DARK MACHINE</p>
<div class='theme-detail-info-block'><p class='theme-time'>年份：2026/10</p><span class='theme-number'> 共7集 </span></div></div>
</a>
<a href='animeRef.php?sn=99' class='theme-list-main'>
<div class='show-view-number'><p>512</p></div>
<div class='theme-info-block'><p class='theme-name'>舊作</p>
<div class='theme-detail-info-block'><p class='theme-time'>年份：2004/04</p><span class='theme-number'> 共51集 </span></div></div>
</a>
</div>
<div class='page_number'><a href='?page=2&sort=1'>2</a><a href='?page=3&sort=1'>3</a><a href='?page=69&sort=1'>69</a></div>
"""


def video_page(video):
    blocks = [{'@context': 'https://schema.org', '@type': 'WebSite', 'name': 'x'}, video]
    return ('<html><head><script type="application/ld+json">'
            + json.dumps(blocks, ensure_ascii=False) + '</script></head><body></body></html>')


VIDEO = {
    '@type': 'VideoObject',
    'name': '火影忍者 [1]',
    'aggregateRating': {'@type': 'AggregateRating', 'ratingValue': '4.7', 'ratingCount': 3186,
                        'bestRating': 5, 'worstRating': 1},
    'interactionStatistic': [{'@type': 'InteractionCounter', 'userInteractionCount': 201049}],
    'contentRating': '輔12級',
    'director': {'@type': 'Person', 'name': '伊達勇登'},
    'productionCompany': {'@type': 'Organization', 'name': 'ぴえろ'},
    'thumbnailUrl': 'https://p2.example/thumb.JPG',
    'description': '火影忍者 [1] 線上看!',
}


class ParseCount(unittest.TestCase):
    def test_units(self):
        self.assertEqual(catalog.parse_count('3.8萬'), 38000)
        self.assertEqual(catalog.parse_count('1.2億'), 120000000)
        self.assertEqual(catalog.parse_count('9,876'), 9876)
        self.assertEqual(catalog.parse_count('512'), 512)

    def test_unreadable(self):
        self.assertIsNone(catalog.parse_count(''))
        self.assertIsNone(catalog.parse_count('n/a'))


class WeekSchedule(unittest.TestCase):
    def test_items_in_page_order_with_weekday(self):
        items = catalog.parse_week_schedule(HOME)
        self.assertEqual([i['sn'] for i in items], [52855, 52844, 52857])
        self.assertEqual(items[0], {'weekday': '週一', 'time': '00:00', 'sn': 52855,
                                    'name': '來自遠方', 'episode': '第8集'})
        self.assertEqual(items[2]['weekday'], '週日')   # absolute href accepted

    def test_missing_schedule_is_a_parse_error(self):
        with self.assertRaises(catalog.CatalogParseError):
            catalog.parse_week_schedule('<html><body>改版了</body></html>')


class AnimeList(unittest.TestCase):
    def test_cards(self):
        result = catalog.parse_anime_list(LIST)
        self.assertEqual(result['last_page'], 69)
        first, second = result['items']
        self.assertEqual(first, {'ref_sn': 114188, 'name': '闇機 DARK MACHINE', 'year': '2026/10',
                                 'episodes': 7, 'views_text': '3.8萬', 'views': 38000,
                                 'image': 'https://p2.example/0000148362.JPG'})
        self.assertEqual((second['ref_sn'], second['episodes'], second['views'], second['image']),
                         (99, 51, 512, ''))

    def test_filters_come_from_the_filter_links(self):
        f = catalog.parse_anime_list(LIST)['filters']
        self.assertEqual(f['tags'], ['全部', '動作'])
        self.assertEqual(f['category'], ['全部', '電影'])
        self.assertEqual(f['target'], ['全部', '闔家觀賞'])

    def test_single_page_has_last_page_1(self):
        html = LIST.split("<div class='page_number'>")[0]
        self.assertEqual(catalog.parse_anime_list(html)['last_page'], 1)

    def test_unrelated_page_is_a_parse_error(self):
        with self.assertRaises(catalog.CatalogParseError):
            catalog.parse_anime_list('<html><body>login required</body></html>')


class VideoMeta(unittest.TestCase):
    def test_fields(self):
        meta = catalog.parse_video_meta(video_page(VIDEO))
        self.assertEqual(meta['series_name'], '火影忍者')
        self.assertEqual((meta['rating'], meta['rating_count'], meta['views']), (4.7, 3186, 201049))
        self.assertEqual((meta['director'], meta['studio'], meta['content_rating']),
                         ('伊達勇登', 'ぴえろ', '輔12級'))

    def test_unrated_series(self):
        video = dict(VIDEO)
        del video['aggregateRating']
        meta = catalog.parse_video_meta(video_page(video))
        self.assertIsNone(meta['rating'])
        self.assertIsNone(meta['rating_count'])

    def test_no_video_object_is_a_parse_error(self):
        with self.assertRaises(catalog.CatalogParseError):
            catalog.parse_video_meta('<script type="application/ld+json">{"@type":"WebSite"}</script>')
        with self.assertRaises(catalog.CatalogParseError):
            catalog.parse_video_meta('<script type="application/ld+json">{broken</script>')


class RefRedirect(unittest.TestCase):
    def test_location(self):
        self.assertEqual(catalog.video_sn_from_location('https://ani.gamer.com.tw/animeVideo.php?sn=16844'), 16844)
        self.assertEqual(catalog.video_sn_from_location('animeVideo.php?sn=5'), 5)
        self.assertIsNone(catalog.video_sn_from_location('https://ani.gamer.com.tw/'))
        self.assertIsNone(catalog.video_sn_from_location(None))


class AppendFollow(unittest.TestCase):
    def test_appends_with_name_as_comment(self):
        self.assertEqual(catalog.append_follow('111 all #舊番\n', 222, '新番'), '111 all #舊番\n222 #新番\n')

    def test_adds_missing_trailing_newline(self):
        self.assertEqual(catalog.append_follow('111', 222), '111\n222\n')

    def test_empty_file(self):
        self.assertEqual(catalog.append_follow('', 5, 'x'), '5 #x\n')

    def test_already_listed_returns_none(self):
        self.assertIsNone(catalog.append_follow('# 註解\n@分類\n222 latest <名> #c\n', 222))

    def test_commented_out_sn_is_not_tracked(self):
        self.assertEqual(catalog.append_follow('#222\n', 222), '#222\n222\n')

    def test_closes_an_open_category(self):
        text = '@熱門\n111\n'
        self.assertEqual(catalog.append_follow(text, 222, 'n'), '@熱門\n111\n@\n222 #n\n')
        # already closed: no second '@'
        self.assertEqual(catalog.append_follow('@熱門\n111\n@\n', 222), '@熱門\n111\n@\n222\n')

    def test_name_cannot_inject_a_line_or_mode(self):
        self.assertEqual(catalog.append_follow('', 1, 'a\n999 all #b'), '1 #a 999 all b\n')


if __name__ == '__main__':
    unittest.main()
