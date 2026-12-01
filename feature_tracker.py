import argparse


class FeatureTracker:

    def __init__(self):
        self.parser = argparse.ArgumentParser()

        # Basic stuff
        self.parser.add_argument('-t', '--testing_mode', action='store_true')

        # Switches for individual features
        self.parser.add_argument('-ar', '--auto_reacts', action='store_true')
        self.parser.add_argument('-cc',
                                 '--chore_calendar',
                                 action='store_true')
        self.parser.add_argument('-es', '--emote_speller', action='store_true')
        self.parser.add_argument('-m', '--memes', action='store_true')
        self.parser.add_argument('-ot', '--ow_tracker', action='store_true')
        self.parser.add_argument('-oc', '--owl_calendar', action='store_true')
        self.parser.add_argument('-p', '--pugs', action='store_true')
        self.parser.add_argument('-tc',
                                 '--twitch_checker',
                                 action='store_true')
        self.parser.add_argument('-comms',
                                 '--custom_commands',
                                 action='store_true')
        self.parser.add_argument('-d', '--database', action='store_true')
        self.parser.add_argument('-hc', '--hockey_calendar', action='store_true')
        self.parser.add_argument('-fp', '--fantasy_pwhl', action='store_true')

        # Switches for for feature groups
        self.parser.add_argument('-mb', '--memebot', action='store_true')
        self.parser.add_argument('-cb', '--chorebot', action='store_true')
        self.parser.add_argument('-hk', '--hokbot', action='store_true')
        self.parser.add_argument('-hockey', '--hockeybot', action='store_true')
        self.parser.add_argument('-w', '--weatherman', action='store_true')
        self.parser.add_argument('-all', '--all_features', action='store_true')

        self.feature_groups = {
            'memebot': [
                'auto_reacts', 'emote_speller', 'memes', 'ow_tracker', 'pugs',
                'twitch_checker'
            ],
            'chorebot': [
                'chore_calendar',
            ],
            'hokbot': [
                'database',
            ],
            'hockeybot': [
                'hockey_calendar',
                'fantasy_pwhl',
            ],
            'weatherman': [
                'twitch_checker',
            ],
            'all_features': [
                'auto_reacts',
                'chore_calendar',
                'emote_speller',
                'memes',
                'ow_tracker',
                'owl_calendar',
                'pugs',
                'twitch_checker',
                'custom_commands',
                'database',
                'hockey_calendar',
                'fantasy_pwhl',
            ],
        }

        self.args = self.parser.parse_args()

    def isTestingMode(self):
        return self.args.testing_mode

    def isChorebot(self):
        return self.args.chorebot

    def isHoKbot(self):
        return self.args.hokbot

    def isHockeybot(self):
        return self.args.hockeybot

    def isTheWeatherMan(self):
        return self.args.weatherman

    def isEnabled(self, feature):
        vs = vars(self.args)
        if feature not in vs:
            raise Exception('Unknown feature: ' + str(feature))

        if vs[feature]:
            return True

        for fg, fs in self.feature_groups.items():
            if feature in fs and fg in vs and vs[fg]:
                return True
        return False

    def printEnabledFeature(self):
        features = self.feature_groups['all_features']
        enabled_features = [f for f in features if self.isEnabled(f)]
        disabled_features = [f for f in features if not self.isEnabled(f)]
        print('--------------------')
        print('| Enabled Features |')
        print('--------------------')
        for ef in enabled_features:
            print('    ' + ef)

        print('---------------------')
        print('| Disabled Features |')
        print('---------------------')
        for df in disabled_features:
            print('    ' + df)
